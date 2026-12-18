import os
from supabase import create_client, Client
from typing import Dict, List, Optional
import logging

from notifications import queue_enabled

logger = logging.getLogger(__name__)

class SupabaseDB:
    def __init__(self):
        print("Initializing SupabaseDB...")
        
        # Get Supabase credentials from environment variables
        supabase_url = os.environ.get('SUPABASE_URL')
        supabase_key = os.environ.get('SUPABASE_SERVICE_KEY')  # Use service key for backend operations
        
        print(f"SUPABASE_URL: {'SET' if supabase_url else 'NOT SET'}")
        print(f"SUPABASE_SERVICE_KEY: {'SET' if supabase_key else 'NOT SET'}")
        
        if not supabase_url or not supabase_key:
            error_msg = "SUPABASE_URL and SUPABASE_SERVICE_KEY environment variables must be set"
            print(f"ERROR: {error_msg}")
            raise ValueError(error_msg)
        
        try:
            print("Creating Supabase client...")
            self.client: Client = create_client(supabase_url, supabase_key)
            print("Supabase client created successfully!")
        except Exception as e:
            print(f"ERROR creating Supabase client: {e}")
            raise
    
    def create_tables(self):
        """Create all necessary tables for both bots"""
        # This will be handled via Supabase dashboard/SQL editor
        # We'll define the schema there
        pass
    
    # ------------------------------------------------------------------
    # Show tracking (see migrations/001_show_tracking.sql). Unlike the
    # slash-command helpers below, these raise on any database error: the
    # scrape cycle must stop rather than mistake a failed read for "no shows".
    # Each takes the site name: 'houseseats' or 'fillaseat'.
    # ------------------------------------------------------------------
    TRACKING_COLUMNS = 'id, name, url, image_url, status, last_seen_at, missing_scans, missing_since, alert_pending, last_alerted_at'

    def get_listed_shows(self, site: str) -> Dict[str, Dict]:
        """Every show currently marked as listed, keyed by ID."""
        response = (self.client.table(f'{site}_all_shows')
                    .select(self.TRACKING_COLUMNS).eq('status', 'listed').execute())
        return {row['id']: row for row in response.data}

    def get_shows(self, site: str, show_ids) -> Dict[str, Dict]:
        """The stored rows for these IDs, keyed by ID. Unknown IDs are absent."""
        show_ids = list(show_ids)
        if not show_ids:
            return {}
        response = (self.client.table(f'{site}_all_shows')
                    .select(self.TRACKING_COLUMNS).in_('id', show_ids).execute())
        return {row['id']: row for row in response.data}

    def save_shows(self, site: str, rows: List[Dict]):
        """Insert or update show rows in one statement. first_seen_date is never
        sent, so it is set on insert and left alone on update."""
        if rows:
            self.client.table(f'{site}_all_shows').upsert(rows, on_conflict='id').execute()

    def get_pending_alerts(self, site: str) -> List[Dict]:
        columns = self.TRACKING_COLUMNS
        if queue_enabled():
            columns += ', notification_occurrence_id, notification_reason'
        response = (self.client.table(f'{site}_all_shows')
                    .select(columns).eq('alert_pending', True).execute())
        return response.data

    def mark_alerted(self, site: str, show_ids, alerted_at: str):
        show_ids = list(show_ids)
        if show_ids:
            (self.client.table(f'{site}_all_shows')
             .update({'alert_pending': False, 'last_alerted_at': alerted_at})
             .in_('id', show_ids).execute())

    # Performance dates (see migrations/002_performances.sql); these raise too.
    def get_shows_due_for_date_check(self, site: str, limit: int) -> List[Dict]:
        """Listed shows whose dates were checked longest ago, never-checked first."""
        response = (self.client.table(f'{site}_all_shows')
                    .select('id, name, url, image_url, dates_checked_at')
                    .eq('status', 'listed')
                    .order('dates_checked_at', nullsfirst=True)
                    .limit(limit).execute())
        return response.data

    def get_performance_states(self, site: str, show_id: str) -> Dict[str, Dict]:
        """Every performance stored for a show, by ID."""
        response = (self.client.table(f'{site}_performances')
                    .select('id, starts_at, alert_pending, last_alerted_at, first_seen_at, missing_checks')
                    .eq('show_id', show_id).execute())
        return {row['id']: row for row in response.data}

    def set_performances_missing(self, site: str, counts: Dict[str, int]):
        """Set missing_checks per performance ({id: count}); one update per distinct count."""
        by_count: Dict[int, list] = {}
        for perf_id, count in counts.items():
            by_count.setdefault(count, []).append(perf_id)
        for count, ids in by_count.items():
            (self.client.table(f'{site}_performances')
             .update({'missing_checks': count}).in_('id', ids).execute())

    def rearm_performances(self, site: str, performance_ids, now: str):
        """Flag returned dates for an alert again. first_seen_at restarts so the
        delivery window counts from now."""
        performance_ids = list(performance_ids)
        if performance_ids:
            (self.client.table(f'{site}_performances')
             .update({'alert_pending': True, 'first_seen_at': now, 'missing_checks': 0})
             .in_('id', performance_ids).execute())

    def insert_performances(self, site: str, rows: List[Dict]):
        """Insert new performances; ones already stored are left as they are."""
        if rows:
            (self.client.table(f'{site}_performances')
             .upsert(rows, on_conflict='id', ignore_duplicates=True).execute())

    def set_dates_checked(self, site: str, show_id: str, checked_at: str):
        (self.client.table(f'{site}_all_shows')
         .update({'dates_checked_at': checked_at}).eq('id', show_id).execute())

    def get_pending_performances(self, site: str) -> List[Dict]:
        response = (self.client.table(f'{site}_performances')
                    .select('id, show_id, starts_at, label, first_seen_at').eq('alert_pending', True).execute())
        return response.data

    def mark_performances_alerted(self, site: str, performance_ids, alerted_at: str):
        performance_ids = list(performance_ids)
        if performance_ids:
            (self.client.table(f'{site}_performances')
             .update({'alert_pending': False, 'last_alerted_at': alerted_at})
             .in_('id', performance_ids).execute())

    def discard_pending_performances(self, site: str, performance_ids):
        """Stop a pending date from being alerted without recording an alert, so
        last_alerted_at (and the return cooldown) stays as it was."""
        performance_ids = list(performance_ids)
        if performance_ids:
            (self.client.table(f'{site}_performances')
             .update({'alert_pending': False})
             .in_('id', performance_ids).execute())

    # ------------------------------------------------------------------
    # Slash-command helpers: these log errors and return empty results.
    # ------------------------------------------------------------------
    def add_houseseats_user_blacklist(self, user_id: int, show_id: str):
        """Add a show to user's HouseSeats blacklist"""
        try:
            data = {'user_id': user_id, 'show_id': show_id}
            response = self.client.table('houseseats_user_blacklists').upsert(data, on_conflict='user_id,show_id').execute()
            logger.info(f"Added show {show_id} to user {user_id} HouseSeats blacklist")
        except Exception as e:
            logger.error(f"Error adding to HouseSeats blacklist: {e}")
    
    def remove_houseseats_user_blacklist(self, user_id: int, show_id: str):
        """Remove a show from user's HouseSeats blacklist"""
        try:
            response = self.client.table('houseseats_user_blacklists').delete().eq('user_id', user_id).eq('show_id', show_id).execute()
            logger.info(f"Removed show {show_id} from user {user_id} HouseSeats blacklist")
        except Exception as e:
            logger.error(f"Error removing from HouseSeats blacklist: {e}")
    
    def get_houseseats_user_blacklists(self, user_id: int) -> List[str]:
        """Get user's HouseSeats blacklisted shows"""
        try:
            response = self.client.table('houseseats_user_blacklists').select('show_id').eq('user_id', user_id).execute()
            return [row['show_id'] for row in response.data]
        except Exception as e:
            logger.error(f"Error fetching HouseSeats user blacklists: {e}")
            return []
    
    def get_houseseats_user_blacklists_for_shows(self, show_ids: List[str]) -> Dict[int, set]:
        """Get all user blacklists for specific show IDs"""
        try:
            response = self.client.table('houseseats_user_blacklists').select('user_id, show_id').in_('show_id', show_ids).execute()
            user_blacklists = {}
            for row in response.data:
                user_id = row['user_id']
                show_id = row['show_id']
                if user_id not in user_blacklists:
                    user_blacklists[user_id] = set()
                user_blacklists[user_id].add(show_id)
            return user_blacklists
        except Exception as e:
            logger.error(f"Error fetching HouseSeats user blacklists for shows: {e}")
            return {}
    
    def get_houseseats_all_shows_name(self, show_id: str) -> Optional[str]:
        """Get show name by ID from HouseSeats all shows"""
        try:
            response = self.client.table('houseseats_all_shows').select('name').eq('id', show_id).execute()
            if response.data:
                return response.data[0]['name']
            return None
        except Exception as e:
            logger.error(f"Error fetching HouseSeats show name: {e}")
            return None
    
    def get_houseseats_current_shows_name(self, show_id: str) -> Optional[str]:
        """Get show name by ID from HouseSeats current shows"""
        try:
            response = self.client.table('houseseats_all_shows').select('name').eq('id', show_id).eq('status', 'listed').execute()
            if response.data:
                return response.data[0]['name']
            return None
        except Exception as e:
            logger.error(f"Error fetching HouseSeats current show name: {e}")
            return None
    
    def get_houseseats_user_blacklists_names(self, user_id: int) -> List[str]:
        """Get names of user's blacklisted HouseSeats shows"""
        try:
            response = self.client.table('houseseats_user_blacklists').select('houseseats_all_shows(name)').eq('user_id', user_id).execute()
            return [f"• **`{row['houseseats_all_shows']['name']}`**" for row in response.data if row['houseseats_all_shows']]
        except Exception as e:
            logger.error(f"Error fetching HouseSeats user blacklist names: {e}")
            # Fallback method
            try:
                blacklist_response = self.client.table('houseseats_user_blacklists').select('show_id').eq('user_id', user_id).execute()
                show_ids = [row['show_id'] for row in blacklist_response.data]
                if show_ids:
                    shows_response = self.client.table('houseseats_all_shows').select('name').in_('id', show_ids).execute()
                    return [f"• **`{row['name']}`**" for row in shows_response.data]
                return []
            except Exception as e2:
                logger.error(f"Error in fallback method: {e2}")
                return []
    
    def get_houseseats_current_shows(self) -> List[Dict]:
        """Get all HouseSeats current shows"""
        try:
            response = self.client.table('houseseats_all_shows').select('id, name, url, image_url').eq('status', 'listed').order('name').execute()
            return response.data
        except Exception as e:
            logger.error(f"Error fetching HouseSeats current shows: {e}")
            return []
    
    def get_houseseats_all_shows(self) -> List[Dict]:
        """Get all HouseSeats shows ever seen"""
        try:
            response = self.client.table('houseseats_all_shows').select('*').order('first_seen_date', desc=True).execute()
            return response.data
        except Exception as e:
            logger.error(f"Error fetching HouseSeats all shows: {e}")
            return []
    
    def add_fillaseat_user_blacklist(self, user_id: int, show_id: str):
        """Add a show to user's FillASeat blacklist"""
        try:
            data = {'user_id': user_id, 'show_id': show_id}
            response = self.client.table('fillaseat_user_blacklists').upsert(data, on_conflict='user_id,show_id').execute()
            logger.info(f"Added show {show_id} to user {user_id} FillASeat blacklist")
        except Exception as e:
            logger.error(f"Error adding to FillASeat blacklist: {e}")
    
    def remove_fillaseat_user_blacklist(self, user_id: int, show_id: str):
        """Remove a show from user's FillASeat blacklist"""
        try:
            response = self.client.table('fillaseat_user_blacklists').delete().eq('user_id', user_id).eq('show_id', show_id).execute()
            logger.info(f"Removed show {show_id} from user {user_id} FillASeat blacklist")
        except Exception as e:
            logger.error(f"Error removing from FillASeat blacklist: {e}")
    
    def get_fillaseat_user_blacklists(self, user_id: int) -> List[str]:
        """Get user's FillASeat blacklisted shows"""
        try:
            response = self.client.table('fillaseat_user_blacklists').select('show_id').eq('user_id', user_id).execute()
            return [row['show_id'] for row in response.data]
        except Exception as e:
            logger.error(f"Error fetching FillASeat user blacklists: {e}")
            return []
    
    def get_fillaseat_user_blacklists_for_shows(self, show_ids: List[str]) -> Dict[int, set]:
        """Get all user blacklists for specific show IDs"""
        try:
            response = self.client.table('fillaseat_user_blacklists').select('user_id, show_id').in_('show_id', show_ids).execute()
            user_blacklists = {}
            for row in response.data:
                user_id = row['user_id']
                show_id = row['show_id']
                if user_id not in user_blacklists:
                    user_blacklists[user_id] = set()
                user_blacklists[user_id].add(show_id)
            return user_blacklists
        except Exception as e:
            logger.error(f"Error fetching FillASeat user blacklists for shows: {e}")
            return {}
    
    def get_fillaseat_all_shows_name(self, show_id: str) -> Optional[str]:
        """Get show name by ID from FillASeat all shows"""
        try:
            response = self.client.table('fillaseat_all_shows').select('name').eq('id', show_id).execute()
            if response.data:
                return response.data[0]['name']
            return None
        except Exception as e:
            logger.error(f"Error fetching FillASeat show name: {e}")
            return None
    
    def get_fillaseat_current_shows_name(self, show_id: str) -> Optional[str]:
        """Get show name by ID from FillASeat current shows"""
        try:
            response = self.client.table('fillaseat_all_shows').select('name').eq('id', show_id).eq('status', 'listed').execute()
            if response.data:
                return response.data[0]['name']
            return None
        except Exception as e:
            logger.error(f"Error fetching FillASeat current show name: {e}")
            return None
    
    def get_fillaseat_user_blacklists_names(self, user_id: int) -> List[str]:
        """Get names of user's blacklisted FillASeat shows"""
        try:
            response = self.client.table('fillaseat_user_blacklists').select('fillaseat_all_shows(name)').eq('user_id', user_id).execute()
            return [f"• **`{row['fillaseat_all_shows']['name']}`**" for row in response.data if row['fillaseat_all_shows']]
        except Exception as e:
            logger.error(f"Error fetching FillASeat user blacklist names: {e}")
            # Fallback method
            try:
                blacklist_response = self.client.table('fillaseat_user_blacklists').select('show_id').eq('user_id', user_id).execute()
                show_ids = [row['show_id'] for row in blacklist_response.data]
                if show_ids:
                    shows_response = self.client.table('fillaseat_all_shows').select('name').in_('id', show_ids).execute()
                    return [f"• **`{row['name']}`**" for row in shows_response.data]
                return []
            except Exception as e2:
                logger.error(f"Error in fallback method: {e2}")
                return []
    
    def get_fillaseat_current_shows(self) -> List[Dict]:
        """Get all FillASeat current shows"""
        try:
            response = self.client.table('fillaseat_all_shows').select('id, name, url, image_url').eq('status', 'listed').order('name').execute()
            return response.data
        except Exception as e:
            logger.error(f"Error fetching FillASeat current shows: {e}")
            return []
    
    def get_fillaseat_all_shows(self) -> List[Dict]:
        """Get all FillASeat shows ever seen"""
        try:
            response = self.client.table('fillaseat_all_shows').select('*').order('first_seen_date', desc=True).execute()
            return response.data
        except Exception as e:
            logger.error(f"Error fetching FillASeat all shows: {e}")
            return [] 