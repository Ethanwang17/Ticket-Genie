insert into notification_recipients (id, label, active, activated_at)
  values ('cccccccc-cccc-4ccc-8ccc-cccccccccccc', 'Concurrency', true, now() - interval '1 day');
insert into houseseats_all_shows (id, name, url, status, last_seen_at, last_alerted_at) values
  ('9100', 'Concurrent One', 'https://example.invalid/9100', 'listed', now() - interval '1 minute', now() - interval '1 day'),
  ('9101', 'Concurrent Two', 'https://example.invalid/9101', 'listed', now() - interval '1 minute', now() - interval '1 day');
