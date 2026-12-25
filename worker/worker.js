// Jarvis Feeds gate — the only way into the private R2 feed bucket.
//
// The bucket itself has no public access. Every request must carry the
// feed read secret as `Authorization: Bearer <secret>`; the secret is a
// Worker secret (env.FEED_READ_SECRET), set with `wrangler secret put`,
// never stored in this repo. A wrong or missing header gets a bare 401 —
// no hint about which part failed.
//
// Path map (everything else is 404):
//   /  or  /manifest        -> cameras/manifest.json
//   /cameras/<key>.jpg      -> cameras/<key>.jpg
//   /cameras/<key>/history/<epoch>.jpg
//                           -> cameras/<key>/history/<epoch>.jpg
//   /house                  -> house/house.json
//   /weather                -> weather/weather.json

const STATIC_ROUTES = {
  "/": "cameras/manifest.json",
  "/manifest": "cameras/manifest.json",
  "/house": "house/house.json",
  "/weather": "weather/weather.json",
};

function keyForPath(pathname) {
  if (Object.prototype.hasOwnProperty.call(STATIC_ROUTES, pathname)) {
    return STATIC_ROUTES[pathname];
  }
  // Archive frames: /cameras/<key>/history/<epoch>.jpg, epoch digits only.
  const history = pathname.match(/^\/cameras\/([a-z0-9-]+)\/history\/(\d+)\.jpg$/);
  if (history) {
    return `cameras/${history[1]}/history/${history[2]}.jpg`;
  }
  // Camera keys are lowercase words and dashes (garage-cam, nuggz-crate-cam).
  const camera = pathname.match(/^\/cameras\/([a-z0-9-]+)\.jpg$/);
  if (camera) {
    return `cameras/${camera[1]}.jpg`;
  }
  return null;
}

function isHistoryKey(key) {
  return /^cameras\/[a-z0-9-]+\/history\/\d+\.jpg$/.test(key);
}

export default {
  async fetch(request, env) {
    // Fail closed if the secret was never configured.
    if (!env.FEED_READ_SECRET) {
      return new Response("Unauthorized", { status: 401 });
    }
    if (request.headers.get("Authorization") !== `Bearer ${env.FEED_READ_SECRET}`) {
      return new Response("Unauthorized", { status: 401 });
    }

    const key = keyForPath(new URL(request.url).pathname);
    if (!key) {
      return new Response("Not Found", { status: 404 });
    }

    const object = await env.FEED_BUCKET.get(key);
    if (!object) {
      return new Response("Not Found", { status: 404 });
    }

    const headers = new Headers();
    object.writeHttpMetadata(headers);
    headers.set("etag", object.httpEtag);
    // History frames are immutable once written — cache them hard. Latest
    // stills change every cycle, so a short cache is safe and saves reads;
    // JSON is the freshness signal for readers and the watchdog — no-store.
    let cacheControl = "no-store";
    if (isHistoryKey(key)) {
      cacheControl = "public, max-age=3600";
    } else if (key.endsWith(".jpg")) {
      cacheControl = "public, max-age=20";
    }
    headers.set("Cache-Control", cacheControl);
    headers.set("X-Robots-Tag", "noindex");

    return new Response(object.body, { headers });
  },
};
