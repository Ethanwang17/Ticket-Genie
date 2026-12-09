// Maps Supabase Auth and PostgREST errors to the states the page can show.

export function classifySignInError(error) {
  const code = error?.code || '';
  if (error?.status === 429 || code === 'over_request_rate_limit') return 'rate_limited';
  return 'unavailable';
}

export function classifyRpcError(error) {
  const code = error?.code || '';
  const status = error?.status;
  if (code === '42501') return 'denied';
  if (status === 401 || code === 'PGRST301' || code === 'PGRST302' || code === 'PGRST303'
      || /jwt/i.test(error?.message || '')) {
    return 'session';
  }
  return 'unavailable';
}
