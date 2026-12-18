export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(
      fetch("https://read-later-bot-esos.onrender.com/health", {
        headers: { "User-Agent": "Cloudflare-Worker-KeepAlive" }
      })
    );
  },
  async fetch(request, env, ctx) {
    const r = await fetch("https://read-later-bot-esos.onrender.com/health");
    return new Response("Ping status: " + r.status);
  }
};
