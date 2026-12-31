// @jsprismarine 0.30.0 forgot to list some of its own files as importable.
// shortcut: remove this once a fixed release is out
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
const root = "node_modules/@jsprismarine/";
for (const name of readdirSync(root)) {
    const file = `${root}${name}/package.json`, pkg = JSON.parse(readFileSync(file, "utf8"));
    if (!pkg.exports) continue;
    pkg.exports["./*"] ??= "./dist/*.js";
    writeFileSync(file, JSON.stringify(pkg, null, 2));
}
