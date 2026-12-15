const ACCOUNTS = {
  demo: {
    url: (process.env.SNAPSHOT_URL || "").replace(/\/+$/, ""),
    token: process.env.SNAPSHOT_TOKEN || "",
  },
  live: {
    url: (process.env.SNAPSHOT_URL_LIVE || "").replace(/\/+$/, ""),
    token: process.env.SNAPSHOT_TOKEN_LIVE || "",
  },
};

module.exports = async (req, res) => {
  const key = (req.query && req.query.account) || "demo";
  const account = ACCOUNTS[key];
  if (!account || !account.url || !account.token) {
    res.status(500).json({ error: `snapshot config missing for account "${key}"` });
    return;
  }
  try {
    const upstream = await fetch(`${account.url}/analytics`, {
      headers: { Authorization: `Bearer ${account.token}` },
      cache: "no-store",
    });
    const text = await upstream.text();
    res.status(upstream.status);
    res.setHeader("Content-Type", "application/json");
    res.setHeader("Cache-Control", "no-store");
    res.send(text);
  } catch (error) {
    res.status(502).json({ error: `analytics upstream failed: ${String(error)}` });
  }
};
