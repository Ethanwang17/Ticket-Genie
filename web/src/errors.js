// Maps Supabase Auth and PostgREST errors to the states the page can show.

export function classifySignInError(error) {
  const code = error?.code || '';
  const status = error?.status;
  const message = error?.message || '';
  if (status === 429 || code === 'over_email_send_rate_limit' || code === 'over_request_rate_limit') {
    return 'rate_limited';
  }
  if (code === 'otp_disabled' || code === 'signup_disabled' || code === 'user_not_found'
      || /signups? not allowed/i.test(message)) {
    return 'not_invited';
  }
  if (code === 'email_address_invalid' || code === 'validation_failed') return 'invalid_email';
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
