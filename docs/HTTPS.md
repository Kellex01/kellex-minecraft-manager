# Open the manager over HTTPS with Nginx Proxy Manager

This gives the manager a name with a padlock, such as `https://minecraft-admin.example.com`,
in place of `http://192.168.1.50:8765`. You need it for:

- **Passkeys**, which browsers only allow over HTTPS
- **Single sign-on**, because many services refuse an address without it
- Passwords that nobody else on the network can read

This is for the manager's own page. Players do not use it: see [PLAYIT.md](PLAYIT.md) for the game.

**Keep it inside your home.** The steps below need no open ports on your router. Whoever
gets into the manager controls your servers, so from outside, use a VPN such as Tailscale.

## Before you start

- [Nginx Proxy Manager](https://nginxproxymanager.com) is running
- You own a domain. These steps use Cloudflare for its DNS, and other providers work too
- **Sign-in is on** (Settings > Sign-in)

## 1. Point the name at Nginx Proxy Manager

Add a DNS record for `minecraft-admin.example.com` with the **home address of Nginx Proxy
Manager**, not the manager's. Either:

- in your home DNS (Pi-hole, AdGuard Home, OPNsense and so on), or
- in Cloudflare, as an A record set to **DNS only** (grey cloud). If the name then does not
  open at home, your router blocks public names with home addresses. Use your home DNS.

## 2. Get a certificate

Nothing needs to reach your home for this, because Cloudflare vouches for the name.

1. In Cloudflare, make an API token from the **Edit zone DNS** template, for this domain only.
2. In Nginx Proxy Manager, open **Certificates** and add one with **Let's Encrypt via DNS**.
3. Enter the name, pick **Cloudflare** as the DNS provider, and put your token in
   **Credentials File Content** after `dns_cloudflare_api_token=`.

Nginx Proxy Manager keeps the token as plain text, so give it no other permissions.

## 3. Add the proxy host

**Hosts > Proxy Hosts > Add Proxy Host**

| Setting | Value |
|---|---|
| Domain Names | `minecraft-admin.example.com` |
| Scheme | `http` |
| Forward Hostname / IP | the manager's home address, such as `192.168.1.50` |
| Forward Port | `8765` |
| Cache Assets | off |
| Block Common Exploits | on |
| Websockets Support | off, it uses none |
| SSL: certificate | the one from step 2 |
| SSL: Force SSL | on |

In the custom Nginx configuration box, add this line. Restoring a big world can take
longer than the usual 90 seconds:

```nginx
proxy_read_timeout 10m;
```

If both run on the same computer and Nginx Proxy Manager is in Docker, still use the home
address. `127.0.0.1` would mean its own container.

## 4. Finish in the manager

1. Open `https://minecraft-admin.example.com` and sign in.
2. **Passkeys:** add them now, in Settings > Sign-in > My account. A passkey only works at the address it was
   made on.
3. **Single sign-on:** in Settings > Sign-in, set **This manager's address** to the new
   address. Then give your sign-on service the callback address shown there.

The old address keeps working, without HTTPS. To close it, let only Nginx Proxy Manager
reach port 8765 in your firewall. Do that last.

## When something is wrong

| What you see | Look at |
|---|---|
| 502 Bad Gateway | The manager is not running, or the forward address or port is wrong |
| "This request came from another website" | Use the normal HTTPS port, 443. Nginx Proxy Manager before 2.17 drops any other port. If you wrote your own proxy settings, they must pass on the `Host` header |
| No passkey button or an error when adding one | The address must start with `https://` and use a name, not numbers |
| "Too many tries" for everybody | Behind a proxy, all wrong passwords count as coming from one address. After 30, everyone waits 15 minutes |
| 504 after a long restore | The `proxy_read_timeout` line is missing. The work usually still finishes, so check before trying again |
