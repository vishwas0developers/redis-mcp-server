# Local setup: Redis MCP server over an SSH tunnel (read-only by default)

## Source

- Upstream: https://github.com/redis/mcp-redis
- Pinned: tag `0.5.1`, commit `11e67e44358cd6410d5a7e615a29539ccd71a045`, our branch `workspace-custom`. `origin` is our fork; pushing to `upstream` is disabled.
- Changes on top: upstream allow-list commits `b3eb166` and `7d63c75` (cherry-picked), dependency
  upgrades in `uv.lock`, `local/redis_tunnel_launcher.py`, `tests/test_local_tunnel_launcher.py`, this file.

## Install

```
uv sync --frozen --no-dev
```

## Configure

One MCP server entry per Redis instance. The launcher reads these environment variables:

| Name | Value |
|---|---|
| `REDIS_MCP_SSH_HOST` | SSH host |
| `REDIS_MCP_SSH_USER` | SSH user |
| `REDIS_MCP_SSH_KEY` | path to the private key (no passphrase, or loaded in ssh-agent: BatchMode never prompts) |
| `REDIS_MCP_REMOTE_PORT` | `6379` (main) or `6380` (cache), as seen from `127.0.0.1` on the SSH host |
| `REDIS_USERNAME`, `REDIS_PWD` | the read-only Redis ACL user |
| `REDIS_DB` | optional, default 0 |

The SSH host key must already be in `known_hosts` (`StrictHostKeyChecking=yes`). Verify its
fingerprint yourself before adding it. `ssh` also reads your `~/.ssh/config`; keep extra
forwards or proxy commands out of the entry that matches this host.

The launcher fixes the rest and ignores inherited values: loopback host and port, the tool
allow list, no TLS/cluster/Entra ID (SSH encrypts the link), docs search off, and upstream's
`.env` auto-loading off.

## Launch

```
<server-mcp>\redis-mcp-server\.venv\Scripts\python.exe <server-mcp>\redis-mcp-server\local\redis_tunnel_launcher.py
```

To take the variables from a `.env` file (use forward slashes in the key path):

```
uv run --directory <server-mcp>\redis-mcp-server --frozen --no-dev --env-file .env python local/redis_tunnel_launcher.py
```

Do not start `redis-mcp-server` or `src.main` directly: without the launcher every tool,
including the write tools, is exposed.

## Allowed tools

Read mode (the default):

`dbsize`, `get`, `hexists`, `hget`, `hgetall`, `llen`, `lrange`, `scan_all_keys`, `scan_keys`,
`smembers`, `type`, `xrange`, `zrange`

Every other tool is unregistered: it is not listed and calling it returns `Unknown tool`.

### Write and delete modes

Each switch is on only when its value is `true` (any letter case); anything else is off.

- `REDIS_MCP_WRITE=true` adds: `set`, `hset`, `lpush`, `rpush`, `sadd`, `zadd`, `xadd`,
  `json_set`, `json_get`, `publish`, `xgroup_create`, `xack`, `xreadgroup`, `info`,
  `get_indexes`, `get_index_info`, `get_indexed_keys_number`.
- `REDIS_MCP_DELETE=true` (ignored without `REDIS_MCP_WRITE=true`) also adds: `delete`, `hdel`,
  `json_del`, `lpop`, `rpop`, `lrem`, `srem`, `zrem`, `xdel`, `xgroup_destroy`, `expire`, `rename`.

`set`, `hset` and `json_set` overwrite existing values. `hset`, `lpush`, `rpush`, `sadd`,
`zadd`, `xadd` and `json_set` issue `EXPIRE` when given an expiry, and an expiry of zero or
less deletes the key; the launcher does not filter arguments, so only the ACL below stops it.
`info` returns the server's `INFO` sections: no passwords, but versions, file paths and
replication addresses.

Cautions: `scan_all_keys`, `hgetall`, `smembers`, `lrange` and `zrange` have no size limit, so a
huge key or keyspace costs memory and can stall Redis. Anything readable is sent to the AI client.

## Redis ACL (run yourself, on both instances)

```
ACL SETUSER mcp reset on resetchannels ~* -@all +get +hget +hgetall +hexists +lrange +llen +smembers +zrange +xrange +scan +type +ttl +dbsize +select +client|setinfo
```

Then set a password without typing it in plain text: `ACL SETUSER mcp #<sha256-hex-of-password>`.
Persist with `ACL SAVE` (with an `aclfile`) or `CONFIG REWRITE`.

Write mode needs a wider rule for `mcp`, with no delete, flush, config or eval commands. `reset`
removes the password, so set it again afterwards:

```
ACL SETUSER mcp reset on resetchannels &* ~* -@all +get +hget +hgetall +hexists +lrange +llen +smembers +zrange +xrange +scan +type +ttl +dbsize +select +client|setinfo +set +setex +hset +lpush +rpush +sadd +zadd +xadd +publish +xgroup|create +xack +xreadgroup +info
```

For the JSON and search tools, only where those modules are loaded (Redis rejects unknown commands):

```
ACL SETUSER mcp +json.set +json.get +ft._list +ft.info +ft.search
```

- `set` with an expiry uses `SETEX`, which works. The other tools' expiry arguments need `EXPIRE`,
  which is not granted: the value is still written, then the call reports a permission error.
- `&*` allows publishing to every channel; narrow it if needed.

`REDIS_MCP_DELETE=true` needs more rights, which the owner grants on purpose:

```
ACL SETUSER mcp +del +hdel +json.del +lpop +rpop +lrem +srem +zrem +xdel +xgroup|destroy +expire +rename +exists
```

Leave out `+json.del` without the JSON module.

The read-mode notes:

- `-@all` plus only these read commands blocks `FLUSHALL`, `FLUSHDB`, `CONFIG`, `ACL`,
  `SHUTDOWN`, `KEYS`, `INFO`, `CLIENT LIST`, `EVAL` and every write and admin command.
- `+client|setinfo` needs Redis 7.2+. Remove it on older servers.
- Narrow `~*` to your key prefixes if some keys hold secrets or session data.
- Check: `ACL DRYRUN mcp flushall` (Redis 7+) must report no permission.

## Test (fake ssh, no network)

```
uv sync --frozen
uv run --frozen pytest -q
```

Against a real server, after the ACL is in place: start the client, expect 13 tools (30 in write mode, 42 with
delete), call `dbsize`.

`uv sync --frozen` also installs dev tools; `uv sync --frozen --no-dev` removes them again.
