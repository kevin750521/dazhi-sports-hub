import { executeMorningPush, verifyBearerToken } from './line-sports-push.js';

export default async function manualPush(req, res) {
  try {
    const secret = process.env.MANUAL_PUSH_SECRET || process.env.CRON_SECRET || '';
    if (!secret) {
      return res.status(503).json({ ok: false, error: 'Server misconfigured: push secret is not set' });
    }
    if (!verifyBearerToken(req.headers?.authorization, secret)) {
      return res.status(401).json({ ok: false, error: 'Unauthorized' });
    }

    return await executeMorningPush(res);
  } catch (err) {
    console.error(err);
    return res.status(500).json({ ok: false, error: err?.message || String(err) });
  }
}
