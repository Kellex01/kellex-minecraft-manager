// A scripted Bedrock player: joins, stays, leaves. Exit 0 = joined and stayed.
//   node --experimental-ffi player.js HOST PORT SECONDS     (Node 26+)
// tools/rehearse/bedrock.js uses the older connection, which Bedrock 26.60 dropped.
import { Client } from "@jsprismarine/client";
const [host, port, seconds] = process.argv.slice(2);
const t0 = Date.now();
const done = (code, why) => {
    console.log(`${code ? "FAIL" : "PASS"} Bedrock player ${why} (+${((Date.now() - t0) / 1000).toFixed(1)}s)`);
    process.exit(code);
};
const slow = setTimeout(() => done(1, "never got into the world"), 60_000);
const player = new Client({ host, port: +port, displayName: "TestPlayer", network: "nethernet" });
player.on("error", (e) => done(1, `error: ${e.stack ?? e}`));
try {
    await player.connect();
} catch (e) { done(1, `could not join: ${e.stack ?? e} ${e.cause ?? ""}`); }
clearTimeout(slow);
for (let i = 0; i < +seconds; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    if (!player.isConnected()) done(1, "was dropped");
}
player.disconnect();
setTimeout(() => done(0, `joined and stayed ${seconds}s`), 500);
