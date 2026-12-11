do $$
begin
  -- Mute waiting on a replacement: rejected, nothing written, action not consumed.
  assert (select listing_generation = 2 from houseseats_all_shows where id = '9100');
  assert not exists (select from notification_mutes where show_id = '9100');
  assert not exists (select from notification_mute_actions where id = 'a0000000-0000-4000-8000-000000000001');
  -- Replacement waiting on a mute: the mute exists but belongs to the old listing.
  assert (select listing_generation = 2 from houseseats_all_shows where id = '9101');
  assert (select listing_generation = 1 from notification_mutes where show_id = '9101');
end;
$$;
