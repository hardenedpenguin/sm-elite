# Configuration

`smelite.ini`, with paths relative to the file's own folder:

| Section | Keys |
| --- | --- |
| `[server]` | `listen` (comma-separated), `port`, `public` (`read` lets anyone watch, `none` requires a login), `data_dir`, `demo`, `trusted_proxies` |
| `[site]` | `title`, `callsign`, `location`, `welcome` |
| `[nodes]` | `file`: AMI logins in Allmon3 / supermon-ng stanza format (`host`, `port`, `user`, `pass` or `passwd`, `voters`, `multinodes`, `listenlive`) |
| `[favorites]` | `directory` holding Supermon-style `favorites.ini` files. `[general]` favorites show for every node; a `[<node>]` section is for that local node only (clicking one switches the control bar's Local node). Operators can add, rename, reorder, and remove either kind from the Favorites panel: the menu beside **Add** (and the Find a node **+ Favorite** buttons) picks *All nodes* or one node, and an account limited to certain nodes can only change those nodes' lists. A heading row stays above the favorites that follow it, and a column sort reorders favorites inside that group. Operators can download, upload, copy, and rename favorites files from **Files**. An EchoLink favorite shows its station name from Asterisk before anyone connects. Double-click uses the link command stored in the file, including a permanent connect or monitor. A favorites row whose command is not a link shows as a button that runs that command. **Settings → Favorites grid** shows those favorites as large buttons; one tap connects |
| `[commands]` | `file` with the command templates for the More commands menu. The usual linking, incoming, autopatch, telemetry, and status commands are added to the menu when the file does not already list them |
| `[database]` | `url`, `file`, `private` (your own node names, see [Private node names](node-names.md)), `refresh_minutes` for the AllStar node directory |
| `[stats]` | `enabled`, `min_gap_seconds` between favorites scans (default 20, floor 10, max 300, non-finite falls back to the default). One scan posts the whole list to AllStarLink `POST /v1/stats/multi-nodes` (3,600 requests/hour/IP, at most 500 nodes). Online means the node still has a current stats post (the multi-nodes reply has no registration time). The Keyed column is `stats.lastkeyup`, the last receiver key-up the stats server recorded. A hub with no radio often leaves that empty, because network audio does not set it. A rise in transmit time or key-up count is not treated as a key-up. A heat mark means the node is keyed now, or its receiver keyed in the last 3 minutes. The Busy column is transmit time divided by uptime. A favorite whose name, call, or location contains "parrot" keeps its keyed time and is left out of that heat mark |
| `[history]` | `enabled`, `keep_days` for last heard, `action_days` for the [action log](action-log.md) (default 90) |
| `[admin]` | `enabled`, `config_dir` (`/etc/asterisk`), `log_file`, `connect_log` (default `/var/log/asterisk/connectlog`; Asterisk writes this when `logger.conf` has a `connectlog` channel), `helper` |
| `[sounds]` | `directory`, `engine` (`auto`, `asl-tts`, or `piper`; default `auto`), `voices` (Piper `.onnx` models; default from asl3-tts.conf `voice_dir`, else `/var/lib/piper-tts`), `asl_tts`, `piper`, `sox`, `max_chars` (see [Announce](announce.md)) |
| `[system]` | `services` to show on the System page |
| `[dvswitch]` | `file` with the DVSwitch bridges and talkgroups (default `dvswitch.ini`, see [DVSwitch](dvswitch.md)) |

The root helper that saves files works only in fixed folders: `/etc/asterisk`, `/etc/sm-elite`, and `/usr/local/share/asterisk/sounds`. You can point `[admin] config_dir`, `[sounds] directory`, or the config file itself (`--config`, `SMELITE_CONFIG`) somewhere else, and SM-Elite will read from there, but the Admin page then refuses to save those files, restore them from a settings backup, or save and delete announcements. Playing existing sounds still works. See [Admin](admin.md).
