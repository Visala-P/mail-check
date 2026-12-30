import 'dotenv/config';
import express from 'express';
import { Client } from '@opensearch-project/opensearch';
import pg from 'pg';

const indices = (process.env.OPENSEARCH_INDICES || 'candidates,jobs')
  .split(',').map(s => s.trim()).filter(Boolean);

const os = new Client({
  node: process.env.OPENSEARCH_URL,
  auth: process.env.OPENSEARCH_USER
    ? { username: process.env.OPENSEARCH_USER, password: process.env.OPENSEARCH_PASSWORD }
    : undefined,
  ssl: { rejectUnauthorized: process.env.OPENSEARCH_INSECURE_TLS !== 'true' },
});

const pool = new pg.Pool(); // reads PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD

const app = express();
app.use(express.static('public'));

// Search: same idea as typing a word in OpenSearch Dashboards (Discover)
app.get('/api/search', async (req, res) => {
  const q = String(req.query.q || '').trim();
  const size = Math.min(parseInt(req.query.size) || 20, 100);
  const from = Math.max(parseInt(req.query.from) || 0, 0);
  try {
    const query = q
      ? { simple_query_string: { query: q, fields: ['*'], default_operator: 'or', lenient: true } }
      : { match_all: {} };
    const r = await os.search({
      index: indices.join(','),
      body: { query, size, from, track_total_hits: true },
    });
    res.json({
      total: r.body.hits.total.value,
      hits: r.body.hits.hits.map(h => ({ index: h._index, id: h._id, score: h._score, source: h._source })),
    });
  } catch (e) {
    console.error(e.message);
    res.status(500).json({ error: e.message });
  }
});

app.get('/api/health', async (_req, res) => {
  const out = {};
  try { out.opensearch = (await os.cluster.health()).body.status; } catch (e) { out.opensearch = 'error: ' + e.message; }
  try { await pool.query('select 1'); out.postgres = 'ok'; } catch (e) { out.postgres = 'error: ' + e.message; }
  res.json(out);
});

app.listen(process.env.PORT || 3000, () =>
  console.log(`Open http://localhost:${process.env.PORT || 3000}`));
