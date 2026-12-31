# The API for other programs

For a home dashboard, a script or an approval page of your own.

1. Turn on sign-in, open **Settings > Sign-in**, and make a key under **Keys for other
   programs**. Copy it then: it is not shown again.
2. Send it with every request: `Authorization: Bearer ksm_...`

| A key that can | May also |
|---|---|
| **Look** | see which servers run and who is playing, and read the allowlist |
| **Players** | add and remove players |
| **Manage** | start, stop, switch, back up and update |

Keys reach only the addresses below. Give each program its own, so you can remove one
without breaking the rest.

## Addresses

| Request | What it does | Key |
|---|---|---|
| `GET /api/v1/servers` | Every server, and whether only `one_at_a_time` may run | Look |
| `GET /api/v1/servers/ID` | One server | Look |
| `GET /api/v1/servers/ID/allowlist` | Who may join | Look |
| `POST /api/v1/servers/ID/allowlist/add` | Let `{"name": "Sam"}` in | Players |
| `POST /api/v1/servers/ID/allowlist/remove` | Take `{"name": "Sam"}` off | Players |
| `POST /api/v1/servers/ID/start` or `/stop` | Start or stop it | Manage |
| `POST /api/v1/servers/ID/switch` | Start this one. Stops the servers on its port first, or all others if only 1 may run | Manage |
| `POST /api/v1/servers/ID/backup` | Stop it, back it up, start it again | Manage |
| `POST /api/v1/servers/ID/update` | The same, and install newer versions. For Java, that includes mods, plugins and Geyser | Manage |

Every answer has `success`. When it is `false`, `reason` says why.

`switch`, `backup` and `update` take an optional `{"warning_minutes": 5}` for the players,
answer at once, and go on by themselves. Meanwhile `busy` says what is happening. After
that, `last_job` has `ok`, `said` and `at`.

```json
{"id": "survival-2026-12-27-1430", "name": "Survival", "type": "bedrock", "version": "1.26.71.1",
 "running": true, "players": ["Sam"], "max_players": "10", "port": "19142", "allowlist_on": true,
 "last_backup": "2026-12-27T01:00:41", "busy": null,
 "last_job": {"ok": true, "said": "Backed up", "at": "2026-12-27T01:00:43"}}
```

```bash
curl -H "Authorization: Bearer $KEY" https://minecraft-admin.example.com/api/v1/servers
```
