// Bedrock player through Geyser, old connection method (RakNet). Exit codes as java.js.
const b = require('bedrock-protocol')
const { Versions, CURRENT_VERSION } = require('bedrock-protocol/src/options')
const [host, port, asked = 'newest', hold = 20] = process.argv.slice(2)
const version = asked === 'newest' ? CURRENT_VERSION : asked
const t0 = Date.now()
let spawned = false
const done = (code, why) => { console.log(`${['PASS', 'FAIL', '', 'UNKNOWN'][code]} ${version} ${why} (+${((Date.now() - t0) / 1000).toFixed(1)}s)`); process.exit(code) }
if (!Versions[version]) done(3, 'not supported by bedrock-protocol')
setTimeout(() => done(1, 'timed out before joining'), 50000)
process.on('uncaughtException', e => done(3, 'client library error: ' + String(e.message).slice(0, 300)))
// raknet-native only: the pure-JS backends time out against Geyser.
const c = b.createClient({ host, port: +port, username: 'RehearseBedrock', offline: true, version, skipPing: true, raknetBackend: 'raknet-native' })
c.on('spawn', () => { spawned = true; setTimeout(() => done(0, `joined and stayed ${hold}s`), hold * 1000) })
c.on('disconnect', p => done(1, 'server said: ' + String(p.message || p.reason).replace(/\s+/g, ' ').slice(0, 400)))
c.on('kick', p => done(1, 'kicked: ' + JSON.stringify(p).slice(0, 400)))
c.on('error', e => { if (!spawned) console.log('client error:', String(e.message || e).slice(0, 200)) })
c.on('close', () => done(1, spawned ? 'dropped after joining' : 'no connection'))
