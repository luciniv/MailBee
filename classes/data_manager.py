import asyncio
import json
import os
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Dict, List

import aiomysql
import redis.asyncio as redis
from dotenv import load_dotenv
from tenacity import retry, stop_after_attempt, wait_random_exponential

from utils.helpers import Ticket
from utils.logger import *

load_dotenv()
db_user = os.getenv("DB_USER")
db_password = os.getenv("DB_PASSWORD")
db_name = os.getenv("DB_NAME")
db_host = os.getenv("DB_HOST")
redis_url = os.getenv("REDIS_URL")

REDIS_TTL = 60 * 60 * 12  # 12 hours


class DataManager:
    def __init__(self, bot):
        self.bot = bot
        self.db_pool = None
        self.access_roles = []  # TODO: switch uses to redis
        self.monitored_channels = []  # TODO: remove with Mantid
        self.mod_ids = {}  # TODO: remove with Mantid
        self.redis_url = redis_url
        self.redis = None
        self.ticket_count = 0
        self.ticket_count_v2 = 0
        self.flush_lock = asyncio.Lock()

    async def log_retry(retry_state):
        logger.warning(
            f"Retrying after exception: {retry_state.outcome.exception()}\n"
            f"Next retry in {retry_state.next_action.sleep:.2f} seconds"
        )

    """
    -------------------------------------------------------------------------
    --------------------- DATABASE MANAGEMENT FUNCTIONS ---------------------
    -------------------------------------------------------------------------
    """

    # mySQL DB connection function, creates a single connection pool where
    # connections are open and closed from
    @retry(
        wait=wait_random_exponential(multiplier=6, min=2, max=20),
        stop=stop_after_attempt(3),
        before_sleep=log_retry,
    )
    async def connect_to_db(self):
        if self.db_pool is None:
            try:
                self.db_pool = await aiomysql.create_pool(
                    user=db_user,
                    password=db_password,
                    db=db_name,
                    host=db_host,
                    port=25060,
                    autocommit=True,
                )
                logger.success("Database connection established")

            except Exception as e:
                logger.exception(f"Error connecting to database: {e}")
                raise

    # Closes DB upon bot shutdown or critical state
    async def close_db(self):
        if self.db_pool is not None:
            try:
                self.db_pool.close()
                await self.db_pool.wait_closed()
                self.db_pool = None
                logger.success("Database connection pool closed")

            except Exception as e:
                logger.error(f"Error closing database connection pool: {e}")

    # mySQL query executor
    @retry(
        wait=wait_random_exponential(multiplier=4, min=2, max=20),
        stop=stop_after_attempt(3),
        before_sleep=log_retry,
    )
    async def execute_query(
        self,
        query: str,
        fetch_results: bool = True,
        execute_many: bool = False,
        content=None,
        timeout=6,
    ):
        result = None

        try:
            # Check if connection pool exists (again)
            if self.db_pool is None:
                logger.warning("Connection pool not found: Reconnecting...")
                await self.connect_to_db()

            conn = await self.db_pool.acquire()

            if conn is None:
                logger.warning("Connection not acquired from pool: Reconnecting...")
                await self.connect_to_db()
                conn = await self.db_pool.acquire()

            async with conn.cursor() as cursor:
                if execute_many:
                    if not content or not isinstance(content, list):
                        raise ValueError(
                            "Content for 'execute_many' must be a list of tuples"
                        )

                    # Begin a transaction
                    await conn.begin()
                    try:
                        await asyncio.wait_for(
                            cursor.executemany(query, content), timeout=timeout
                        )
                        await conn.commit()

                    except asyncio.TimeoutError:
                        await conn.rollback()
                        logger.error(
                            f"Transaction execution timed out after {timeout} seconds"
                        )
                        raise

                    except Exception as e:
                        await conn.rollback()
                        logger.error(f"Error during transaction: {e}")
                        raise
                else:
                    try:
                        await asyncio.wait_for(
                            cursor.execute(query, content), timeout=timeout
                        )

                    except asyncio.TimeoutError:
                        await conn.rollback()
                        logger.error(
                            f"Query execution timed out after {timeout} seconds"
                        )
                        raise

                    except Exception as e:
                        logger.error(f"Error during query: {e}")
                        raise

                    if fetch_results:
                        result = await cursor.fetchall()

        except Exception as e:
            logger.error(f"Unhandled error during query execution: {e}")
            raise

        finally:
            if conn is not None:
                try:
                    self.db_pool.release(conn)

                except Exception as e:
                    logger.exception(f"Failed to release connection: {e}")
        return result

    # DB health check, not currently active
    async def check_db_health(self):
        try:
            async with self.db_pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    # Test connection
                    await cursor.execute("SELECT 1;")
                    await cursor.fetchall()
            return True

        except Exception as e:
            logger.exception(f"Database health check failed: {e}")
            return False

    """ 
    -------------------------------------------------------------------------
    ---------------------- REDIS MANAGEMENT FUNCTIONS -----------------------
    -------------------------------------------------------------------------
    """

    async def set_with_expiry(self, key: str, value: str, expiry: int = REDIS_TTL):
        await self.redis.set(key, value, ex=expiry)

    async def hset_field_with_expiry(
        self, key: str, field: str, value: str, expiry: int = REDIS_TTL
    ):
        await self.redis.hset(key, field, value)
        await self.redis.expire(key, expiry)

    async def hset_with_expiry(self, key: str, data: dict, expiry: int = REDIS_TTL):
        json_data = {field: json.dumps(value) for field, value in data.items()}
        await self.redis.hset(key, mapping=json_data)
        await self.redis.expire(key, expiry)

    # Redis connection function, creates a single connection
    async def connect_to_redis(self):
        if self.redis is None:
            try:
                self.redis = redis.Redis.from_url(self.redis_url, decode_responses=True)
                # Test connection
                await self.redis.ping()
                logger.success("Redis cache connection established")

            except Exception as e:
                logger.error(f"Error connecting to Redis cache: {e}")

    # Closes Redis upon bot shutdown or critical state
    async def close_redis(self):
        if self.redis is not None:
            try:
                await self.redis.aclose()
                logger.success("Redis cache connection closed")

            except Exception as e:
                logger.error(f"Error closing Redis cache connection: {e}")

    """ 
    -------------------------------------------------------------------------
    ---------------------- DATA STATE MANAGEMENT ----------------------------
    -------------------------------------------------------------------------
    """

    async def data_startup(self):
        await self.update_cache()
        # Connect to redis
        await self.connect_to_redis()

        # Pull DB data, send to redis
        # Pull redis data to local variables
        if self.bot.mode == "prod":
            await self.load_status_dicts_from_redis()  # keep local
            await self.load_timers_from_redis()  # keep local
            await self.load_mods_from_redis()
        await self.bot.ticket_queue.start_worker()
        await self.bot.channel_status.start_worker()

    async def data_shutdown(self):
        if self.bot.ticket_queue.queue_worker_task:
            await self.bot.ticket_queue.stop_worker()
        if self.bot.channel_status.channel_status_worker_task:
            await self.bot.channel_status.stop_worker()

        if self.bot.mode == "prod":
            await self.save_status_dicts_to_redis()
            await self.save_timers_to_redis()
            await self.save_mods_to_redis()
        await self.close_db()
        await self.close_redis()

    # Variably controlled local cache updater
    # Handles locally stored and redis caches
    async def update_cache(self, opt: int = 5):
        if opt in (0, 5):
            query = "SELECT * FROM permissions;"
            self.access_roles = await self.execute_query(query)
            logger.debug("'access_roles' cache updated from database")

        if opt in (1, 5):
            query = "SELECT * FROM channel_monitor;"
            self.monitored_channels = await self.execute_query(query)
            logger.debug("'monitored_channels' cache updated from database")

    # Save contents to Redis before shutdown
    async def save_status_dicts_to_redis(self):
        try:
            await self.redis.set(
                "last_update_times",
                json.dumps(self.bot.channel_status.last_update_times),
            )
            await self.redis.set(
                "pending_updates", json.dumps(self.bot.channel_status.pending_updates)
            )

        except Exception as e:
            logger.exception(f"Error saving status to Redis: {e}")

    # Load contents from Redis on startup
    async def load_status_dicts_from_redis(self):
        try:
            self.bot.channel_status.last_update_times = json.loads(
                await self.redis.get("last_update_times") or "{}"
            )
            self.bot.channel_status.pending_updates = json.loads(
                await self.redis.get("pending_updates") or "{}"
            )

            self.bot.channel_status.last_update_times = {
                int(key): int(value)
                for key, value in self.bot.channel_status.last_update_times.items()
            }

            self.bot.channel_status.pending_updates = {
                int(key): value
                for key, value in self.bot.channel_status.pending_updates.items()
            }

        except Exception as e:
            logger.exception(f"Error loading status from Redis: {e}")

    # Save timers to Redis
    async def save_timers_to_redis(self):
        try:
            await self.redis.set("timers", json.dumps(self.bot.channel_status.timers))
        except Exception as e:
            logger.exception(f"Error saving timers to Redis: {e}")

    # Load timers from Redis
    async def load_timers_from_redis(self):
        try:
            self.bot.channel_status.timers = json.loads(
                await self.redis.get("timers") or "{}"
            )
            self.bot.channel_status.timers = {
                int(key): value for key, value in self.bot.channel_status.timers.items()
            }
        except Exception as e:
            logger.error(f"Error loading timers from Redis: {e}")

    # Save timers to Redis
    async def save_mods_to_redis(self):
        try:
            await self.redis.set("mods", json.dumps(self.bot.data_manager.mod_ids))
        except Exception as e:
            logger.exception(f"Error saving mod ids to Redis: {e}")

    # Load timers from Redis
    async def load_mods_from_redis(self):
        try:
            self.bot.data_manager.mod_ids = json.loads(
                await self.redis.get("mods") or "{}"
            )
            self.bot.data_manager.mod_ids = {
                key: int(value) for key, value in self.bot.data_manager.mod_ids.items()
            }
        except Exception as e:
            logger.error(f"Error loading mod ids from Redis: {e}")

    """
    -------------------------------------------------------------------------
    ---------------------- QUEUE MANAGEMENT FUNCTIONS -----------------------
    -------------------------------------------------------------------------
    """

    async def add_ticket_back_queue(self, ticket: Ticket):
        """Add a ticket to the end of the guild’s queue"""
        key = f"ticket_queue:{ticket.guild_id}"
        await self.redis.rpush(key, json.dumps(asdict(ticket)))

    async def add_ticket_front_queue(self, ticket: Ticket):
        """Add a ticket to the front of its guild’s queue"""
        key = f"ticket_queue:{ticket.guild_id}"
        await self.redis.lpush(key, json.dumps(asdict(ticket)))

    async def pop_oldest_ticket(self, guild_id: int) -> Ticket | None:
        """Pop the oldest ticket (front of the queue)"""
        key = f"ticket_queue:{guild_id}"
        data = await self.redis.lpop(key)
        return Ticket(**json.loads(data)) if data else None

    async def remove_ticket_from_queue(
        self, guild_id: int, user_id: int
    ) -> Ticket | None:
        """Remove a ticket anywhere in the queue by its ID"""
        key = f"ticket_queue:{guild_id}"
        items = await self.redis.lrange(key, 0, -1)

        for item in items:
            ticket = json.loads(item)
            if ticket["user_id"] == user_id:
                await self.redis.lrem(key, 1, item)
                return Ticket(**ticket)

        return None

    async def get_queue(self, guild_id: int) -> list[Ticket]:
        """Get all tickets in this guild’s queue."""
        key = f"ticket_queue:{guild_id}"
        items = await self.redis.lrange(key, 0, -1)
        return [Ticket(**json.loads(item)) for item in items]

    async def get_all_queues(self) -> dict[int, list[Ticket]]:
        """Pull all queues into memory: {guild_id: [Ticket, ...]}"""
        result: dict[int, list[Ticket]] = {}
        keys = await self.redis.keys("ticket_queue:*")

        for key in keys:
            guild_id = int(key.split(":")[1])
            items = await self.redis.lrange(key, 0, -1)
            result[guild_id] = [Ticket(**json.loads(item)) for item in items]

        return result

    """
    -------------------------------------------------------------------------
    ---------------------- CONFIG MANAGEMENT FUNCTIONS ----------------------
    -------------------------------------------------------------------------
    """

    """ DATABASE """

    # Add base config (guild + channels)
    async def add_config_to_db(
        self, guild_id, log_id, inbox_id, responses_id, feedback_id, report_id
    ):
        accepting = "This server is not currently accepting tickets."
        query = """
            INSERT INTO config (guildID, logID, inboxID, responsesID, feedbackID, reportID, accepting) 
            VALUES (%s, %s, %s, %s, %s, %s, %s);
            """
        params = (
            guild_id,
            log_id,
            inbox_id,
            responses_id,
            feedback_id,
            report_id,
            accepting,
        )
        await self.execute_query(query, False, False, params)

    # Load server config from the database
    async def load_config_from_db(self, guild_id):
        query = f"""
            SELECT * FROM config
            WHERE guildID = {guild_id};"""
        data = await self.execute_query(query)
        return data

    async def set_ticket_log(self, guild_id, channel_id):
        query = f"""
            UPDATE config
            SET logID = {channel_id}
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    async def set_ticket_inbox(self, guild_id, category_id):
        query = f"""
            UPDATE config
            SET inboxID = {category_id}
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    async def set_ticket_responses(self, guild_id, channel_id):
        query = f"""
            UPDATE config
            SET responsesID = {channel_id}
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    async def set_feedback_thread(self, guild_id, thread_id):
        query = f"""
            UPDATE config
            SET feedbackID = {thread_id}
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    async def set_report_thread(self, guild_id, thread_id):
        query = f"""
            UPDATE config
            SET reportID = {thread_id}
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    async def set_anon_status(self, guild_id, anon):
        query = f"""
            UPDATE config
            SET anon = '{anon}'
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    async def set_ticket_accepting(self, guild_id, accepting):
        # Bound parameters: closed messages are free text and may contain quotes
        query = """
            UPDATE config
            SET accepting = %s
            WHERE guildID = %s;
        """
        await self.execute_query(query, False, False, (accepting, guild_id))

    async def set_greeting(self, guild_id, greeting):
        query = f"""
            UPDATE config
            SET greeting = %s
            WHERE guildID = {guild_id};
            """
        params = greeting
        await self.execute_query(query, False, False, params)

    async def set_closing(self, guild_id, closing):
        query = f"""
            UPDATE config
            SET closing = %s
            WHERE guildID = {guild_id};
            """
        params = closing
        await self.execute_query(query, False, False, params)

    async def set_aps(self, guild_id, aps):
        query = f"""
            UPDATE config
            SET aps = '{aps}'
            WHERE guildID = {guild_id};
        """
        await self.execute_query(query, False)

    """
    -------------------------------------------------------------------------
    ---------------------- TICKET MANAGEMENT FUNCTIONS ----------------------
    -------------------------------------------------------------------------
    """

    # Get all open tickets from database per user
    async def load_tickets_from_db(self, user_id):
        query = f"""
            SELECT guildID, channelID 
            FROM tickets_v2
            WHERE openerID = {user_id}
            AND state = 'open';
            """
        open_tickets = await self.execute_query(query)
        return open_tickets

    async def has_current_ticket(self, guild_id, user_id):
        tickets = await self.bot.data_manager.get_or_load_user_tickets(user_id)
        for ticket in tickets:
            if ticket["guild_id"] == guild_id:
                return True
        return False

    async def get_guild_and_log(self, channel_id):
        query = f"""
            SELECT guildID, logID
            FROM tickets_v2
            WHERE channelID = {channel_id};
            """
        result = await self.execute_query(query)
        return result

    async def get_ticket_history(self, guild_id, user_id):
        query = f"""
            SELECT ticketID, logID, dateOpen, dateClose, closerID, state, typeName 
            FROM tickets_v2 INNER JOIN ticket_types ON tickets_v2.type = ticket_types.typeID
            WHERE tickets_v2.guildID = {guild_id}
            AND tickets_v2.openerID = {user_id}
            ORDER BY dateOpen Desc;
            """
        history = await self.execute_query(query)
        return history

    async def get_ticket_count(self, guild_id, user_id):
        query = f"""
            SELECT COUNT(ticketID)
            FROM tickets_v2
            WHERE tickets_v2.guildID = {guild_id}
            AND tickets_v2.openerID = {user_id};
            """
        count = await self.execute_query(query)
        return count

    async def check_ID_exists(self, ticket_id, guild_id):
        query = f"""
            SELECT openerID
            FROM tickets_v2
            WHERE tickets_v2.ticketID = {ticket_id}
            AND tickets_v2.guildID = {guild_id};
            """
        id = await self.execute_query(query)
        return id

    async def get_ticket_ID(self, channel_id):
        query = f"""
            SELECT ticketID
            FROM tickets_v2
            WHERE tickets_v2.channelID = {channel_id};
            """
        id = await self.execute_query(query)
        return id

    async def get_type_ID(self, channel_id):
        query = f"""
            SELECT type
            FROM tickets_v2
            WHERE tickets_v2.channelID = {channel_id};
            """
        id = await self.execute_query(query)
        return id

    # Create a new ticket entry in the database
    async def create_ticket(self, ticket: Ticket, channel_id, ticket_id, thread_id):
        timestamp = datetime.now(timezone.utc)
        date_open = timestamp.strftime("%Y-%m-%d %H:%M:%S")

        query = f"""
            INSERT IGNORE INTO tickets_v2 (guildID, ticketID, channelID, logID, 
            dateOpen, openerID, state, type, time, robux, hours, queue) VALUES
            ({ticket.guild_id},
            {ticket_id},
            {channel_id},
            {thread_id},
            '{date_open}',
            {ticket.user_id},
            'open',
            {ticket.type_id},
            {ticket.time_taken},
            {ticket.robux_spent},
            {ticket.hours_played},
            {0});
            """
        await self.execute_query(query, False)

    # Update an open database entry as closed
    async def close_ticket(self, channel_id, close_id, close_username):
        timestamp = datetime.now(timezone.utc)
        dateClose = timestamp.strftime("%Y-%m-%d %H:%M:%S")

        query = f"""
            UPDATE tickets_v2
            SET dateClose = '{dateClose}',
                closerID = {close_id},
                closerUN = '{close_username}',
                state = 'closed'
            WHERE channelID = {channel_id};
            """
        await self.execute_query(query, False)

    async def update_rating(self, channel_id, rating):
        query = f"""
            UPDATE tickets_v2
            SET rating = %s
            WHERE channelID = {channel_id};
            """
        params = (rating,)
        await self.execute_query(query, False, False, params)

    """
    -------------------------------------------------------------------------
    ---------------------- AP MANAGEMENT FUNCTIONS --------------------------
    -------------------------------------------------------------------------
    """

    """ DATABASE """

    # Get ID from adjective name
    async def get_adj_id(self, adj):
        query = f"""
            SELECT adjID FROM ap_adjs
            WHERE adj = '{adj}'
            ORDER BY adjID DESC
            LIMIT 1;
            """
        adj_id = await self.execute_query(query)
        return adj_id

    # Get ID from noun name and guild
    async def get_noun_id(self, guild_id, noun):
        query = f"""
            SELECT nounID FROM ap_nouns
            WHERE guildID = {guild_id}
            AND noun = '{noun}'
            ORDER BY nounID DESC
            LIMIT 1;
            """
        noun_id = await self.execute_query(query)
        return noun_id

    # Load all adjectives
    async def load_adjs_from_db(self):
        query = f"""
            SELECT * FROM ap_adjs
            ORDER BY adj ASC;"""
        adjs = await self.execute_query(query)
        return adjs

    # Load all of a guild's ap options
    async def load_nouns_from_db(self, guild_id):
        query = f"""
            SELECT ap_nouns.nounID, ap_nouns.noun FROM
            ap_nouns WHERE ap_nouns.guildID = {guild_id}
            ORDER BY ap_nouns.noun ASC;"""
        nouns = await self.execute_query(query)
        return nouns

    # Load all of a guild's ap options
    async def load_links_from_db(self, guild_id):
        query = f"""
            SELECT ap_links.modID, ap_links.nounID, ap_links.adjID FROM
            ap_links WHERE ap_links.guildID = {guild_id};"""
        links = await self.execute_query(query)
        return links

    async def find_link(self, guild_id, adj_id, noun_id):
        query = f"""
            SELECT modID FROM ap_links
            WHERE guildID = {guild_id}
            AND adjID = {adj_id}
            AND nounID = {noun_id};"""
        mod_id = await self.execute_query(query)
        return mod_id

    # Load specific user's AP from the database
    async def load_ap_from_db(self, guild_id, user_id):
        query = f"""
            SELECT ap_adjs.adj, ap_nouns.noun, ap_nouns.nounURL FROM
            ap_links JOIN ap_adjs ON ap_links.adjID = ap_adjs.adjID
            JOIN ap_nouns ON ap_links.nounID = ap_nouns.nounID
            AND ap_links.guildID = ap_nouns.guildID
            WHERE ap_links.guildID = {guild_id}
            AND ap_links.modID = {user_id};"""
        ap = await self.execute_query(query)
        return ap

    async def load_all_aps(self, guild_id):
        query = f"""
            SELECT ap_adjs.adj, ap_nouns.noun, ap_nouns.nounURL, ap_links.modID FROM
            ap_links JOIN ap_adjs ON ap_links.adjID = ap_adjs.adjID
            JOIN ap_nouns ON ap_links.nounID = ap_nouns.nounID 
            AND ap_links.guildID = ap_nouns.guildID
            WHERE ap_links.guildID = {guild_id}
            ORDER BY ap_nouns.noun ASC;"""
        aps = await self.execute_query(query)
        return aps

    async def add_noun_to_db(self, guild_id, noun, noun_url):
        query = """
            INSERT INTO ap_nouns (guildID, noun, nounURL) 
            VALUES (%s, %s, %s);
            """
        params = (guild_id, noun, noun_url)
        await self.execute_query(query, False, False, params)

    async def add_adj_to_db(self, adj):
        query = """
            INSERT INTO ap_adjs (adj) 
            VALUES (%s);
            """
        params = adj
        await self.execute_query(query, False, False, params)

    async def add_link_to_db(self, guild_id, mod_id, adj_id, noun_id):
        query = """
            INSERT INTO ap_links (guildID, modID, adjID, nounID) 
            VALUES (%s, %s, %s, %s) as new_link
            ON DUPLICATE KEY UPDATE
                adjID = new_link.adjID,
                nounID = new_link.nounID;
            """
        params = (guild_id, mod_id, adj_id, noun_id)
        await self.execute_query(query, False, False, params)
        await self.get_or_load_ap(guild_id, mod_id, get=False)

    async def delete_noun_from_db(self, guild_id, noun_id):
        query = f"""
            DELETE FROM ap_links WHERE guildID = {guild_id} 
            AND nounID = {noun_id};
            DELETE FROM ap_nouns WHERE guildID = {guild_id}
            AND nounID = {noun_id};
            """
        await self.execute_query(query, False)

    async def delete_adj_from_db(self, adj_id):
        query = f"""
            DELETE FROM ap_links WHERE adjID = {adj_id};
            DELETE FROM ap_adjs WHERE adjID = {adj_id};
            """
        await self.execute_query(query, False)

    async def delete_link_from_db(self, guild_id, mod_id):
        query = f"""
            DELETE FROM ap_links 
            WHERE guildID = {guild_id}
            AND modID = {mod_id};
            """
        await self.execute_query(query, False)
        await self.get_or_load_ap(guild_id, mod_id, get=False)

    async def edit_noun_url(self, noun_id, noun_url):
        query = f"""
            UPDATE ap_nouns
            SET nounURL = %s
            WHERE nounID = {noun_id};
            """
        params = (noun_url,)
        await self.execute_query(query, False, False, params)

    def format_random_ap(self, adj, noun, url):
        return {"adj": adj, "noun": noun, "url": url}

    async def generate_random_ap(self, guild_id):
        query = f"""
            SELECT adjs.adj, nouns.noun, nouns.nounURL
            FROM ap_adjs AS adjs
            CROSS JOIN ap_nouns AS nouns
            WHERE nouns.guildID = {guild_id}
            AND (adjs.adjID, nouns.nounID) NOT IN (
                SELECT adjID, nounID FROM ap_links WHERE guildID = {guild_id}
            )
            ORDER BY RAND()
            LIMIT 1;
            """
        ap = await self.execute_query(query)
        formatted = self.format_random_ap(*ap[0])
        return formatted

    """ CACHE """

    def format_aps(self, adj, noun, url):
        return {"adj": adj, "noun": noun, "url": url}

    async def get_or_load_ap(self, guild_id: int, user_id: int, get=True):
        redis_key = f"aps:{guild_id}:{user_id}"
        if get:
            cached = await self.redis.get(redis_key)

            if cached:
                return json.loads(cached)

        ap = await self.load_ap_from_db(guild_id, user_id)

        if not ap:
            await self.set_with_expiry(redis_key, json.dumps(None))
            return None

        formatted = self.format_aps(*ap[0])
        await self.set_with_expiry(redis_key, json.dumps(formatted))
        return formatted

    """
    -------------------------------------------------------------------------
    ---------------------- BLACKLIST MANAGEMENT FUNCTIONS -------------------
    -------------------------------------------------------------------------
    """

    # Get all blacklist entries from database
    async def get_all_blacklist_from_db(self, guild_id):
        query = f"""
            SELECT * from blacklist
            WHERE guildID = {guild_id}
            ORDER BY date ASC;
            """
        blacklist = await self.execute_query(query)
        return blacklist

    # Get one blacklist entry from database
    async def get_blacklist_from_db(self, guild_id, user_id):
        query = f"""
            SELECT userID from blacklist
            WHERE guildID = {guild_id}
            AND userID = {user_id};
            """
        user = await self.execute_query(query)
        return user

    # Add blacklist entry
    async def add_blacklist_to_db(self, guild_id, user_id, reason, mod):
        epoch_time = int(time.time())

        query = """
            INSERT INTO blacklist (guildID, userID, reason, modID, modName, date) 
            VALUES (%s, %s, %s, %s, %s, %s);
            """
        params = (guild_id, user_id, reason, mod.id, mod.name, epoch_time)
        await self.execute_query(query, False, False, params)

    # Delete blacklist entry
    async def delete_blacklist_from_db(self, guild_id, user_id):
        query = f"""
            DELETE FROM blacklist
            WHERE guildID = {guild_id}
            AND userID = {user_id};
            """
        await self.execute_query(query, False)

    """
    -------------------------------------------------------------------------
    ---------------------- TYPE MANAGEMENT FUNCTIONS ------------------------
    -------------------------------------------------------------------------
    """

    # Get ticket types from database
    # TODO add only get active types check
    async def get_types_from_db(self, guild_id):
        query = f"""
            SELECT * FROM ticket_types
            WHERE guildID = {guild_id}
            ORDER BY orderID ASC;
            """
        types = await self.execute_query(query)
        return types

    async def get_types_from_db_v2(self, guild_id: int):
        query = f"""
            SELECT
                typeID, guildID, categoryID, typeName, subType
            FROM ticket_types
            WHERE guildID = {guild_id};
        """
        rows = await self.execute_query(query)

        result = []
        for row in rows:
            type_id, guild_id, category_id, type_name, sub_type = row
            result.append(
                {
                    "type_id": type_id,
                    "guild_id": guild_id,
                    "category_id": category_id,
                    "type_name": type_name,
                    "sub_type": sub_type,
                }
            )
        return result

    def template_form(self, title: str):
        return {
            "title": title,
            "fields": [
                {
                    "label": "Explain your issue in detail.",
                    "placeholder": (
                        "If you have any relevant evidence, "
                        "send it in this DM channel after your "
                        "ticket is created."
                    ),
                    "style": "paragraph",
                    "min_length": 20,
                    "max_length": 1024,
                    "required": True,
                }
            ],
        }

    # Add ticket type
    # Add ticket type safely with parameterized query
    async def add_type_to_db(
        self,
        guild_id,
        order_id,
        category_id,
        type_name,
        type_descrip,
        type_emoji,
        sub_type=-1,
        redirect=None,
        nsfw_category_id=-1,
        ping_roles=[],
    ):
        form_json = self.template_form(type_name)

        query = """
            INSERT INTO ticket_types (guildID, orderID, categoryID, typeName, typeDescrip, typeEmoji, formJson, subType, redirectText, NSFWCategoryID, pingRoles) 
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """
        params = (
            guild_id,
            order_id,
            category_id,
            type_name,
            type_descrip,
            type_emoji,
            json.dumps(form_json),
            sub_type,
            redirect,
            nsfw_category_id,
            json.dumps(ping_roles),
        )

        await self.execute_query(query, False, False, params)

    async def update_type_in_db(
        self,
        type_id,
        category_id,
        type_name,
        type_descrip,
        type_emoji,
        sub_type,
        redirect,
        nsfw_category_id,
        ping_roles,
    ):
        query = """
            UPDATE ticket_types
            SET categoryID = %s,
                typeName = %s,
                typeDescrip = %s,
                typeEmoji = %s,
                subType = %s,
                redirectText = %s,
                NSFWCategoryID = %s,
                pingRoles = %s
            WHERE typeID = %s;
            """
        params = (
            category_id,
            type_name,
            type_descrip,
            type_emoji,
            sub_type,
            redirect,
            nsfw_category_id,
            json.dumps(ping_roles),
            type_id,
        )
        await self.execute_query(query, False, False, params)

    async def delete_type_from_db(self, type_id):
        query = f"""
            DELETE FROM ticket_types
            WHERE typeID = {type_id};
            """
        await self.execute_query(query, False)

    async def set_form(self, type_id, form=None):
        if not form:
            form = self.template_form("Ticket Form")

        query = """
            UPDATE ticket_types
            SET formJson = %s
            WHERE typeID = %s;
            """
        params = (json.dumps(form), type_id)
        await self.execute_query(query, False, False, params)

    async def set_all_ping_roles(self, guild_id, roles):
        types = await self.get_or_load_guild_types(guild_id)
        type_ids = []
        for type in types:
            if int(type["sub_type"]) == -1:
                type_ids.append(type["type_id"])

        query = f"""
            UPDATE ticket_types
            SET pingRoles = %s
            WHERE guildID = {guild_id} 
            AND typeID IN ({', '.join(map(str, type_ids))});
            """
        await self.execute_query(query, False, False, (json.dumps(roles),))
        await self.get_or_load_guild_types(guild_id, False)

    async def set_ping_roles(self, type_id, roles):
        query = """
            UPDATE ticket_types
            SET pingRoles = %s
            WHERE typeID = %s;
            """
        await self.execute_query(query, False, False, (json.dumps(roles), type_id))

    async def update_type_order(self, guild_id, updates):
        query = "UPDATE ticket_types SET orderID = CASE "
        for type_id, order_id in updates:
            query += f"WHEN typeID = {type_id} THEN {order_id} "
        query += f"END WHERE guildID = {guild_id} AND typeID IN ({', '.join(str(type_id) for type_id, _ in updates)});"
        await self.execute_query(query, False)

    """
    -------------------------------------------------------------------------
    ---------------------- STATUS MANAGEMENT FUNCTIONS ----------------------
    -------------------------------------------------------------------------
    """

    def format_statuses(self, status_id, emoji, name):
        return {"status_id": status_id, "emoji": emoji, "name": name}

    async def get_statuses(self, guild_id):
        query = f"""
            SELECT statusID, emoji, name FROM statuses
            WHERE guildID = {guild_id};
            """
        statuses = await self.execute_query(query)
        if statuses:
            return [self.format_statuses(*status) for status in statuses]
        return []

    async def add_status(self, guild_id, emoji, name):
        query = """
            INSERT INTO statuses (guildID, emoji, name) 
            VALUES (%s, %s, %s);
            """
        params = (guild_id, emoji, name)
        await self.execute_query(query, False, False, params)

    async def delete_status(self, status_id):
        query = f"""
            DELETE FROM statuses
            WHERE statusID = {status_id};
            """
        await self.execute_query(query, False)

    """
    -------------------------------------------------------------------------
    ---------------------- PERMISSIONS MANAGEMENT FUNCTIONS -----------------
    -------------------------------------------------------------------------
    """

    async def get_permissions_from_db(self, guild_id):
        query = f"""
            SELECT roleID, permLevel FROM permissions
            WHERE guildID = {guild_id};
            """
        permissions = await self.execute_query(query)
        return permissions

    # Add permission
    async def add_permission_to_db(self, guild_id, roleID, permLevel):
        query = f"""
            INSERT INTO permissions VALUES
            ({guild_id},
            {roleID},
            '{permLevel}');
            """
        await self.execute_query(query, False)
        await self.update_cache(0)
        await self.get_or_load_permissions(guild_id, False)

    async def update_permission_in_db(self, guild_id, roleID, permLevel):
        query = f"""
            UPDATE permissions
            SET permLevel = '{permLevel}'
            WHERE roleID = {roleID};
            """
        await self.execute_query(query, False)
        await self.update_cache(0)
        await self.get_or_load_permissions(guild_id, False)

    # Delete permission
    async def delete_permission_from_db(self, guild_id, roleID):
        query = f"""
            DELETE FROM permissions 
            WHERE roleID = {roleID};
            """
        await self.execute_query(query, False)
        await self.update_cache(0)
        await self.redis.hdel(f"permissions:{guild_id}", str(roleID))

    """
    -------------------------------------------------------------------------
    ---------------------- NOTE MANAGEMENT FUNCTIONS ------------------------
    -------------------------------------------------------------------------
    """

    """ DATABASE """

    async def check_ticket_exists(self, guild_id: int, ticket_id: int) -> bool:
        query = f"""
            SELECT openerID, logID FROM tickets_v2
            WHERE guildID = {guild_id} AND ticketID = {ticket_id}
            LIMIT 1;
            """
        result = await self.execute_query(query)
        opener_id = None
        log_id = None
        if result:
            opener_id, log_id = result[0]
            return True, opener_id, log_id
        return False, None, None

    async def add_note(
        self,
        note_id: int,
        guild_id: int,
        user_id: int,
        ticket_id: int,
        log_id: int,
        author_id: int,
        author_name: str,
        content: str,
    ):
        epoch_time = int(datetime.now(timezone.utc).timestamp())

        query = """
            INSERT INTO notes 
            (noteID, guildID, userID, ticketID, logID, authorID, authorName, date, content)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
            """
        values = (
            note_id,
            guild_id,
            user_id,
            ticket_id,
            log_id,
            author_id,
            author_name,
            epoch_time,
            content,
        )
        await self.execute_query(query, False, False, values)

    async def get_ticket_note_history(self, guild_id: int, ticket_id: int):
        query = f"""
            SELECT *
            FROM notes WHERE
            notes.guildID = {guild_id} AND notes.ticketID = {ticket_id}
            ORDER BY notes.date ASC;
            """
        content = await self.execute_query(query)
        return content

    async def get_user_note_history(self, guild_id: int, user_id: int):
        query = f"""
            SELECT *
            FROM notes WHERE
            notes.guildID = {guild_id} AND notes.userID = {user_id}
            ORDER BY notes.date ASC;
            """
        content = await self.execute_query(query)
        return content

    async def check_note_exists(self, note_id: int, guild_id: int) -> bool:
        query = f"""
            SELECT noteID FROM notes WHERE
            notes.noteID = {note_id} AND notes.guildID = {guild_id};
            """
        content = await self.execute_query(query)
        if content:
            return True
        return False

    async def remove_note(self, note_id: int, guild_id: int):
        query = f"""
            DELETE FROM notes WHERE 
            notes.noteID = {note_id} and notes.guildID = {guild_id};
            """
        await self.execute_query(query, False)

    """ CACHE """

    async def get_next_note_id(self, guild_id: int) -> int:
        key = f"note_counter:{guild_id}"
        return await self.redis.incr(key)

    """
    -------------------------------------------------------------------------
    ---------------------- SNIP MANAGEMENT FUNCTIONS ------------------------
    -------------------------------------------------------------------------
    """

    """ DATABASE """

    # Adds snip to DB
    async def add_snip(
        self,
        guild_id: int,
        author_id: int,
        abbrev: str,
        content: str,
        summary: str = "None",
    ):
        epoch_time = int(time.time())
        query = """
            INSERT INTO snips (guildID, authorID, abbrev, summary, content, date)
            VALUES (%s, %s, %s, %s, %s, %s);
            """
        values = (guild_id, author_id, abbrev, summary, content, epoch_time)
        await self.execute_query(query, False, False, values)

    # Gets snip from DB
    async def get_snip(self, guild_id: int, abbrev: str):
        query = f"""
            SELECT snips.content FROM snips WHERE
            snips.guildID = {guild_id} AND snips.abbrev = '{abbrev}';
            """
        content = await self.execute_query(query)
        return content

    # Get all snips from DB
    async def get_all_snips(self, guild_id: int):
        query = f"""
            SELECT * FROM snips WHERE
            snips.guildID = {guild_id};
            """
        content = await self.execute_query(query)
        return content

    # Removes snip from DB
    async def remove_snip(self, guild_id: int, abbrev: str):
        query = f"""
            DELETE FROM snips WHERE 
            snips.guildID = {guild_id} AND snips.abbrev = '{abbrev}';
            """
        await self.execute_query(query, False)

    """
    -------------------------------------------------------------------------
    ---------------------- AI MANAGEMENT FUNCTIONS -------------------
    -------------------------------------------------------------------------
    """

    async def set_ai_context(self, guild_id: int, context: dict):
        query = f"""
            INSERT INTO ai_context (guildID, context) VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE context = %s;
            """
        params = (guild_id, json.dumps(context), json.dumps(context))
        await self.execute_query(query, False, False, params)

    async def get_ai_context(self, guild_id: int):
        query = f"""
            SELECT context FROM ai_context
            WHERE guildID = {guild_id};
            """
        result = await self.execute_query(query)
        if result:
            return json.loads(result[0][0])
        return None

    async def remove_ai_context(self, guild_id: int):
        query = f"""
            DELETE FROM ai_context
            WHERE guildID = {guild_id};
            """
        await self.execute_query(query, False)

    """ REDIS STARTS HERE!!!!!!! """

    # Returns the next auto-incrementing ticket ID for the given guild
    async def get_next_ticket_id(self, guild_id: int) -> int:
        key = f"ticket_counter:{guild_id}"
        return await self.redis.incr(key)

    async def add_message_link(
        self, channel_id: int, message_id: int, linked_ids: list[int]
    ):
        key = f"linked_msgs:{channel_id}"
        value = json.dumps({"linked": linked_ids})
        await self.redis.hset(key, str(message_id), value)

    async def get_linked_messages(
        self, channel_id: int, message_id: int
    ) -> list[int] | None:
        key = f"linked_msgs:{channel_id}"
        raw = await self.redis.hget(key, str(message_id))
        if raw:
            data = json.loads(raw)
            return data.get("linked", [])
        return None

    async def clear_channel_links(self, channel_id: int):
        key = f"linked_msgs:{channel_id}"
        await self.redis.delete(key)

    def format_config(
        self,
        guild_id,
        log_id,
        inbox_id,
        responses_id,
        feedback_id,
        report_id,
        greeting,
        closing,
        accepting,
        anon,
        blacklisted,
        analytics,
        logging,
        aps,
    ):

        if greeting is None:
            greeting = ""
        if closing is None:
            closing = ""

        return {
            "guild_id": guild_id,
            "log_id": log_id,
            "inbox_id": inbox_id,
            "responses_id": responses_id,
            "feedback_id": feedback_id,
            "report_id": report_id,
            "greeting": greeting,
            "closing": closing,
            "accepting": accepting,
            "anon": anon,
            "blacklisted": blacklisted,
            "analytics": analytics,
            "logging": logging,
            "aps": aps,
        }

    async def get_or_load_config(self, guild_id: int, get=True):
        redis_key = f"config:{guild_id}"
        if get:
            cached = await self.redis.get(redis_key)

            if cached:
                return json.loads(cached)

        config = await self.load_config_from_db(guild_id)
        if not config:
            await self.set_with_expiry(redis_key, json.dumps(None))
            return None

        formatted = self.format_config(*config[0])
        await self.set_with_expiry(redis_key, json.dumps(formatted))
        return formatted

    # Combined load/get user tickets from Redis, with fallback to DB
    async def get_or_load_user_tickets(self, userID: int, get=True) -> list[dict]:
        redis_key = f"user_tickets:{userID}"
        if get:
            redis_key = f"user_tickets:{userID}"
            fields = await self.redis.hgetall(redis_key)

            if fields:
                return [json.loads(data) for data in fields.values()]

        db_tickets = await self.load_tickets_from_db(userID)
        if not db_tickets:
            return []

        for guild_id, channel_id in db_tickets:
            ticket_data = {"guild_id": guild_id, "channel_id": channel_id}
            await self.hset_field_with_expiry(
                redis_key, str(guild_id), json.dumps(ticket_data)
            )

        return [
            dict(guild_id=guild, channel_id=channel) for guild, channel in db_tickets
        ]

    # Delete an open ticket from a user in a specific guild
    async def delete_user_ticket(self, userID: int, guild_id: int):
        redis_key = f"user_tickets:{userID}"
        await self.redis.hdel(redis_key, str(guild_id))

    def format_blacklist_entry(self, userID):
        return {"userID": userID}

    async def get_blacklist_entry(self, guild_id: int, userID: int):
        redis_key = f"blacklist:{guild_id}:{userID}"
        cached = await self.redis.get(redis_key)

        if cached:
            return json.loads(cached)
        else:
            return None

    async def add_blacklist_entry(self, guild_id: int, userID: int, reason: str, mod):
        # Add to DB
        await self.add_blacklist_to_db(guild_id, userID, reason, mod)

        # Add to Redis
        redis_key = f"blacklist:{guild_id}:{userID}"
        await self.redis.set(redis_key, json.dumps({"userID": userID}))

    async def delete_blacklist_entry(self, guild_id: int, userID: int):
        # Delete from DB
        await self.delete_blacklist_from_db(guild_id, userID)

        # Delete from Redis
        redis_key = f"blacklist:{guild_id}:{userID}"
        await self.redis.delete(redis_key)

    def format_snip_entry(self, author_id, abbrev, summary, content, date):
        return {
            "author_id": author_id,
            "abbrev": abbrev,
            "summary": summary,
            "content": content,
            "date": date,
        }

    async def get_or_load_snips(self, guild_id, get=True):
        redis_key = f"snips:{guild_id}"

        if get:
            cached = await self.redis.get(redis_key)
            if cached:
                return json.loads(cached)

        snips = await self.get_all_snips(guild_id)

        if not snips:
            await self.set_with_expiry(redis_key, json.dumps([]))
            return []

        result = []
        for entry in snips:
            _, author_id, abbrev, summary, content, date = entry
            data = self.format_snip_entry(author_id, abbrev, summary, content, date)
            result.append(data)

        await self.set_with_expiry(redis_key, json.dumps(result))
        return result

    def format_guild_type_entry(
        self,
        type_id,
        order_id,
        category_id,
        type_name,
        type_descrip,
        type_emoji,
        form,
        sub_type,
        redirectText,
        nsfw_category_id,
        ping_roles,
    ):
        return {
            "type_id": type_id,
            "order_id": order_id,
            "category_id": category_id,
            "type_name": type_name,
            "type_descrip": type_descrip,
            "type_emoji": type_emoji,
            "form": form,
            "sub_type": sub_type,
            "redirectText": redirectText,
            "nsfw_category_id": nsfw_category_id,
            "ping_roles": json.loads(ping_roles) if ping_roles else [],
        }

    async def get_or_load_guild_types(self, guild_id, get=True):
        redis_key = f"ticket_types:{guild_id}"

        if get:
            cached = await self.redis.get(redis_key)
            if cached:
                return json.loads(cached)

        types = await self.get_types_from_db(guild_id)

        if not types:
            await self.set_with_expiry(redis_key, json.dumps([]))
            return []

        result = []
        for entry in types:
            (
                type_id,
                _,
                order_id,
                category_id,
                type_name,
                type_descrip,
                type_emoji,
                form_json,
                sub_type,
                redirectText,
                nsfw_category_id,
                pingRoles,
            ) = entry
            form = json.loads(form_json)
            data = self.format_guild_type_entry(
                type_id,
                order_id,
                category_id,
                type_name,
                type_descrip,
                type_emoji,
                form,
                sub_type,
                redirectText,
                nsfw_category_id,
                pingRoles,
            )
            result.append(data)

        await self.set_with_expiry(redis_key, json.dumps(result))
        return result

    async def get_ticket_type(self, guild_id: int, type_id: int):
        types = await self.get_or_load_guild_types(guild_id)
        for type in types:
            if type["type_id"] == int(type_id):
                return type
        return None

    # Lazy get or load permissions for a guild
    async def get_or_load_permissions(self, guild_id, get=True):
        redis_key = f"permissions:{guild_id}"
        if get:
            cached = await self.redis.hgetall(redis_key)

            if cached:
                return {
                    int(roleID): json.loads(data)["permLevel"]
                    for roleID, data in cached.items()
                }

        permissions = await self.get_permissions_from_db(guild_id)
        if not permissions:
            return {}

        result = {}
        for roleID, permLevel in permissions:
            data = {"permLevel": permLevel}
            await self.hset_field_with_expiry(redis_key, str(roleID), json.dumps(data))
            result[int(roleID)] = permLevel

        return result

    # Add a ticket to the tickets cache, relies on channel_id
    async def add_ticket(self, channel_id: int, modmail_log_id: int):
        key = f"tickets:{channel_id}"
        try:
            # Redis hash
            await self.redis.hset(key, mapping={"modmail_log_id": modmail_log_id})

        except Exception as e:
            logger.exception(f"Error adding ticket to Redis: {e}")

    # Get a ticket from the cache, returns modmail_log_id (int)
    async def get_ticket(self, channel_id: int):
        key = f"tickets:{channel_id}"
        try:
            ticket_data = await self.redis.hgetall(key)
            if ticket_data:

                return int(ticket_data["modmail_log_id"])
            return None

        except Exception as e:
            logger.exception(f"Error retrieving ticket from Redis: {e}")
            return None

    # Remove one ticket from the cache, relies on channel_id
    async def remove_ticket(self, channel_id: int):
        key = f"tickets:{channel_id}"
        try:
            await self.redis.delete(key)
            return

        except Exception as e:
            logger.exception(f"Error removing ticket from Redis: {e}")
            return

    # Remove one ticket using modmail_message_id (cannot use key lookup)
    async def remove_ticket_modmail(self, modmail_message_id: int):
        try:
            keys = await self.redis.keys("tickets:*")
            if not keys:
                return

            # Iterate through keys to find the matching modmail_message_id
            for key in keys:
                ticket_data = await self.redis.hgetall(key)

                if (
                    ticket_data
                    and int(ticket_data["modmail_log_id"]) == modmail_message_id
                ):
                    await self.redis.delete(key)
                    return

        except Exception as e:
            logger.exception(f"Error removing ticket from Redis: {e}")
            return

    # Returns a list of all channel IDs (cleaned of their Redis table name)
    async def get_all_channel_ids(self) -> List[int]:
        try:
            keys = await self.redis.keys("tickets:*")
            if not keys:
                return []

            # Extract channel IDs from the keys
            channel_ids = [int(key.split(":")[1]) for key in keys]
            return channel_ids

        except Exception as e:
            logger.exception(f"Error retrieving ticket channel IDs from Redis: {e}")
            return []

    # Deletes all tickets (NOT REVERSIBLE)
    async def empty_tickets(self):
        try:
            keys = await self.redis.keys("tickets:*")
            if not keys:
                return

            for key in keys:
                await self.redis.delete(key)
            logger.success(f"Deleted {len(keys)} tickets from Redis")

        except Exception as e:
            logger.exception(f"Error during Redis tickets empty: {e}")

    # Add a ticket message to the messages cache, relies on complete ticket data
    async def add_ticket_message(
        self,
        message_id: int,
        modmail_message_id: int,
        channel_id: int,
        author_id: int,
        date: str,
        message_type: str,
        v2: bool = False,
    ):
        key = ""
        mapping = {}

        if v2:
            key = f"ticket_messages_v2:{message_id}"
            mapping = {
                "channelID": channel_id,
                "authorID": author_id,
                "date": date,
                "type": message_type,
            }
        else:
            key = f"ticket_messages:{message_id}"
            mapping = {
                "modmail_messageID": modmail_message_id,
                "channelID": channel_id,
                "authorID": author_id,
                "date": date,
                "type": message_type,
            }
        try:
            await self.redis.hset(key, mapping=mapping)
            if v2:
                self.ticket_count_v2 += 1
            else:
                self.ticket_count += 1

            # Batch flush cache if 20 messages have collected
            if self.ticket_count > 19:
                await self.flush_messages()

            if self.ticket_count_v2 > 19:
                await self.flush_messages_v2()

        except Exception as e:
            logger.exception(f"Error adding ticket message to Redis: {e}")

    # Remove one ticket message from the cache, relies on the ticket's message_id
    async def remove_ticket_message(self, message_id: int, v2: bool = False):
        key = f"ticket_messages:{message_id}"
        try:
            await self.redis.delete(key)

        except Exception as e:
            logger.exception(f"Error removing ticket message from Redis: {e}")
            raise

    # Deletes all ticket messages (NOT REVERSIBLE)
    async def empty_messages(self, v2: bool = False):
        try:
            keys = await self.redis.keys("ticket_messages:*")
            if not keys:
                return

            for key in keys:
                await self.redis.delete(key)
            logger.success(f"Deleted {len(keys)} ticket messages from Redis")

        except Exception as e:
            logger.exception(f"Error during Redis empty: {e}")

    # Deletes all ticket messages (NOT REVERSIBLE)
    async def empty_messages_v2(self, v2: bool = False):
        try:
            keys = await self.redis.keys("ticket_messages_v2:*")
            if not keys:
                return

            for key in keys:
                await self.redis.delete(key)
            logger.success(f"Deleted {len(keys)} ticket messages_v2 from Redis")

        except Exception as e:
            logger.exception(f"Error during Redis empty: {e}")

    # Copies all ticket messages to DB, then deletes them
    # Uses asyncio.Lock() to ensure another flush cannot occur before the current flush is done
    async def flush_messages(self):
        # Get the lock
        async with self.flush_lock:
            try:
                keys = await self.redis.keys("ticket_messages:*")
                if not keys:
                    return

                messages_to_insert = []
                for key in keys:
                    message = await self.redis.hgetall(key)
                    # Extract message ID from the key
                    messageID = key.split(":")[1]
                    if message:
                        messages_to_insert.append(
                            (
                                message["modmail_messageID"],
                                messageID,
                                message["channelID"],
                                message["authorID"],
                                message["date"],
                                message["type"],
                            )
                        )

                # Attempt SQL transaction, roll back changes if any message fails to insert
                query = """
                    INSERT INTO ticket_messages (modmail_messageID, messageID, channelID, authorID, date, type)
                    VALUES (%s, %s, %s, %s, %s, %s) AS messages
                    ON DUPLICATE KEY UPDATE 
                        modmail_messageID = messages.modmail_messageID,
                        channelID = messages.channelID,
                        authorID = messages.authorID,
                        date = messages.date,
                        type = messages.type; 
                        """
                await self.execute_query(query, False, True, messages_to_insert)

            except Exception as e:
                logger.exception(f"Error during cache flush: {e}")
            else:
                # Delete only processed keys from Redis
                for key in keys:
                    await self.redis.delete(key)

                self.ticket_count = 0

    # Copies all ticket messages_v2 to DB, then deletes them
    # Uses asyncio.Lock() to ensure another flush cannot occur before the current flush is done
    async def flush_messages_v2(self):
        # Get the lock
        async with self.flush_lock:
            try:
                keys = await self.redis.keys("ticket_messages_v2:*")
                if not keys:
                    return

                messages_to_insert = []
                for key in keys:
                    message = await self.redis.hgetall(key)
                    # Extract message ID from the key
                    messageID = key.split(":")[1]
                    if message:
                        messages_to_insert.append(
                            (
                                message["channelID"],
                                messageID,
                                message["authorID"],
                                message["date"],
                                message["type"],
                            )
                        )

                # Attempt SQL transaction, roll back changes if any message fails to insert
                query = """
                        INSERT INTO ticket_messages_v2 (channelID, messageID, authorID, date, type)
                        VALUES (%s, %s, %s, %s, %s) AS messages
                        ON DUPLICATE KEY UPDATE 
                            channelID = messages.channelID,
                            authorID = messages.authorID,
                            date = messages.date,
                            type = messages.type; 
                            """
                await self.execute_query(query, False, True, messages_to_insert)

            except Exception as e:
                logger.exception(f"Error during v2 cache flush: {e}")
            else:
                # Delete only processed keys from Redis
                for key in keys:
                    await self.redis.delete(key)

                self.ticket_count_v2 = 0
