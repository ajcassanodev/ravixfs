"""One-off probe: what does Tank01 getNFLDepthCharts return?

Run on the server (key stays in env, never printed):
  cd /opt/ravixfs-staging && set -a && . /etc/ravixfs.env && set +a && python3 -m poller.depth_probe
Prints structure + one team's defensive entries, truncated.
"""
import json
import os
import urllib.request

HOST = "tank01-nfl-live-in-game-real-time-statistics-nfl.p.rapidapi.com"


def main():
    key = os.environ.get("TANK01_API_KEY", "").strip()
    if not key:
        print("no TANK01_API_KEY in env")
        return
    req = urllib.request.Request(
        f"https://{HOST}/getNFLDepthCharts",
        headers={"x-rapidapi-key": key, "x-rapidapi-host": HOST,
                 "User-Agent": "ravixfs-live/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    body = data.get("body", data)
    print(type(body).__name__,
          len(body) if hasattr(body, "__len__") else "")
    print(json.dumps(body, indent=1)[:4000])


if __name__ == "__main__":
    main()
