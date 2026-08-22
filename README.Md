# Hardened Minecraft IP-Alias Wake System

This keeps the original network architecture:

- The Raspberry Pi temporarily claims the Minecraft server IP while the PC is asleep.
- The Pi listens for a real Minecraft login attempt and sends Wake-on-LAN.
- **The Pi keeps the alias during PC boot** instead of immediately releasing it.
- Once repeated ARP probes see the PC's real MAC, the Pi removes the alias.
- Minecraft traffic then goes directly to the PC; the Pi never proxies gameplay packets.
- The PC uses a systemd timer instead of cron for idle shutdown.

## Before installing

1. Copy `example.env` to `.env`.
2. Set your real server MAC, IP, domain, Minecraft port, and Docker container.
3. Keep the Minecraft IP assigned only to the real PC normally. The Pi will add it only while the PC is asleep.
4. Make sure the Pi and PC use the same Layer-2 LAN and that Wake-on-LAN already works.

`SERVER_CIDR` and `NETWORK_INTERFACE` can be left blank for automatic detection. If the Pi has multiple network interfaces, set both explicitly.

## Install/update the Pi

```bash
sudo ./setup.sh proxy .env
```

## Install/update the Minecraft PC

```bash
sudo ./setup.sh server .env
```

The same command can be rerun later after editing the Python files or `.env`.

## Logs

Pi:

```bash
sudo journalctl -u mc-server-proxy.service -f
```

PC regulator:

```bash
sudo journalctl -u mc-server-regulator.service
```

Timer status:

```bash
sudo systemctl status mc-server-regulator.timer
```

## Important behavior

### Status ping

A Minecraft server-list refresh does not wake the PC.

### Join attempt

A real Login handshake causes the Pi to send WOL and disconnect the client with `CUSTOM_KICK_MESSAGE`.

### PC boot

The Pi keeps the Minecraft IP while the PC is booting. This prevents the endpoint from disappearing immediately after WOL.

### PC awake

The Pi requires repeated ARP confirmation of `SERVER_MAC_ADDRESS` before releasing the IP alias. It then waits up to `MINECRAFT_READY_WAIT_SECONDS` for the Minecraft TCP port to become reachable for logging/diagnostics.

### IP conflict

If an unexpected MAC answers for `SERVER_IP`, the Pi refuses to claim the address and logs the conflict.

## Migration from the old install

`setup.sh proxy` overwrites the old `mc-server-proxy.service` with the hardened unit.

`setup.sh server` removes cron entries containing `server-regulator.py` or `mc-server-regulator` and replaces them with the systemd timer.

The old `deploy.sh` and `install.sh` are no longer needed.

