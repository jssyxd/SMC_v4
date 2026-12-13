const SNAPSHOT_URL = (process.env.SNAPSHOT_URL || "").replace(/\/+$/, "");
const SNAPSHOT_TOKEN = process.env.SNAPSHOT_TOKEN || "";

module.exports = async (req, res) => {
  if (!SNAPSHOT_URL || !SNAPSHOT_TOKEN) {
    res.status(500).json({ error: "SNAPSHOT_URL and SNAPSHOT_TOKEN must be set" });
    return;
  }
  try {
    const upstream = await fetch(`${SNAPSHOT_URL}/history`, {
      headers: { Authorization: `Bearer ${SNAPSHOT_TOKEN}` },
      cache: "no-store",
    });
    const text = await upstream.text();
    res.status(upstream.status);
    res.setHeader("Content-Type", "application/json");
    res.setHeader("Cache-Control", "no-store");
    res.send(text);
  } catch (error) {
    res.status(502).json({ error: `history upstream failed: ${String(error)}` });
  }
};
