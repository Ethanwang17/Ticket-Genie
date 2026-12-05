import os
from supabase import create_client, Client
from typing import Dict, List, Optional
import logging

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
    # Scrape-cycle operations. Unlike the slash-command helpers below, these
    # raise on any database error: the scrape cycle must stop rather than
    # mistake a failed read for "no shows stored" and alert on every show.
    # ------------------------------------------------------------------
    @staticmethod
    def _rows(shows: Dict[str, Dict]) -> List[Dict]:
        return [
            {'id': show_id, 'name': info['name'], 'url': info['url'], 'image_url': info['image_url']}
            for show_id, info in shows.items()
        ]

    def _get_current_shows(self, site: str) -> Dict[str, Dict]:
        response = self.client.table(f'{site}_current_shows').select('*').execute()
        return {row['id']: {'name': row['name'], 'url': row['url'], 'image_url': row['image_url']}
                for row in response.data}

    def _get_known_ids(self, site: str, show_ids) -> set:
        """IDs from show_ids that are already in the all-shows history."""
        show_ids = list(show_ids)
        if not show_ids:
            return set()
        response = self.client.table(f'{site}_all_shows').select('id').in_('id', show_ids).execute()
        return {row['id'] for row in response.data}

    def _add_to_all_shows(self, site: str, shows: Dict[str, Dict]):
        if shows:
            self.client.table(f'{site}_all_shows').upsert(self._rows(shows), on_conflict='id').execute()
            logger.info(f"Upserted {len(shows)} {site} all shows")

    def _replace_current_shows(self, site: str, shows: Dict[str, Dict]):
        """Make the current-shows table match shows.

        Upserts first, then deletes only the rows that are no longer listed, so a
        failure part-way never leaves the table empty."""
        if not shows:
            raise ValueError("Refusing to replace current shows with an empty list")
        table = f'{site}_current_shows'
        self.client.table(table).upsert(self._rows(shows), on_conflict='id').execute()
        self.client.table(table).delete().not_.in_('id', list(shows.keys())).execute()
        logger.info(f"Replaced {site} current shows ({len(shows)} listed)")

    def get_houseseats_existing_shows(self) -> Dict[str, Dict]:
        return self._get_current_shows('houseseats')

    def get_houseseats_known_ids(self, show_ids) -> set:
        return self._get_known_ids('houseseats', show_ids)

    def add_to_houseseats_all_shows(self, shows: Dict[str, Dict]):
        self._add_to_all_shows('houseseats', shows)

    def replace_houseseats_current_shows(self, shows: Dict[str, Dict]):
        self._replace_current_shows('houseseats', shows)

    def get_fillaseat_existing_shows(self) -> Dict[str, Dict]:
        return self._get_current_shows('fillaseat')

    def get_fillaseat_known_ids(self, show_ids) -> set:
        return self._get_known_ids('fillaseat', show_ids)

    def add_to_fillaseat_all_shows(self, shows: Dict[str, Dict]):
        self._add_to_all_shows('fillaseat', shows)

    def replace_fillaseat_current_shows(self, shows: Dict[str, Dict]):
        self._replace_current_shows('fillaseat', shows)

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
            response = self.client.table('houseseats_current_shows').select('name').eq('id', show_id).execute()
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
            response = self.client.table('houseseats_current_shows').select('*').order('name').execute()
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
            response = self.client.table('fillaseat_current_shows').select('name').eq('id', show_id).execute()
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
            response = self.client.table('fillaseat_current_shows').select('*').order('name').execute()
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