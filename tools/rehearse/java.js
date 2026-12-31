// Unmodded Java player. Exit 0 = joined and stayed, 1 = refused or dropped, 3 = this library cannot speak the version.
const mc = require('minecraft-protocol')
const md = require('minecraft-data')
const [host, port, hold = 20] = process.argv.slice(2)
const t0 = Date.now()
const done = (code, why) => { console.log(`${['PASS', 'FAIL', '', 'UNKNOWN'][code]} ${why} (+${((Date.now() - t0) / 1000).toFixed(1)}s)`); process.exit(code) }
setTimeout(() => done(1, 'timed out before joining'), 50000)
mc.ping({ host, port: +port }, (e, r) => {
  if (e) return done(1, 'no answer to ping: ' + e.message)
  const want = r.version.protocol
  const version = [...mc.supportedVersions].reverse().find(v => md(v) && md(v).version.version === want)
  if (!version) return done(3, `minecraft-protocol has no support for ${r.version.name} (protocol ${want}) yet`)
  let spawned = false
  const c = mc.createClient({ host, port: +port, username: 'RehearseJava', auth: 'offline', version })
  // Vanilla answers these pings; the library does not, and Fabric waits forever without it.
  c.on('ping', p => { if (c.state !== 'login') c.write('pong', { id: p.id }) })
  c.on('position', p => {
    c.write('teleport_confirm', { teleportId: p.teleportId })
    if (!spawned) { spawned = true; setTimeout(() => done(0, `${r.version.name} joined and stayed ${hold}s`), hold * 1000) }
  })
  for (const ev of ['disconnect', 'kick_disconnect']) c.on(ev, p => done(1, 'server said: ' + JSON.stringify(p).slice(0, 600)))
  c.on('error', e => console.log('client error:', String(e.message).slice(0, 200)))
  c.on('end', r => done(1, (spawned ? 'dropped after joining: ' : 'dropped before joining: ') + r))
})
