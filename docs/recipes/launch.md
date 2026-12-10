# Launch

Before a launch, put load on **your own** site from several of your machines at
once, and see where it bends.

> **Only load-test sites you own or have written permission to test.** A load
> test of someone else's site is an attack on it, and may break the law and
> your provider's terms. Check that your host, CDN or firewall allows load
> tests, and tell whoever runs the site first.

Replaces: hosted load testing (Grafana Cloud k6: 500 virtual-user hours a month
at $0, then from $0.15 per virtual-user hour plus a $19 monthly platform fee).
Prices and sources: [README](README.md#what-it-replaces-and-what-that-costs).
A hosted service sends load from many regions and far more machines; your
machines send it from where they are, limited by your upload speed.

## locust

**Ran here,** against a test site on `127.0.0.1`: two pieces of 10 users for
20 seconds; about 140 requests each, no failures, a median of 6 ms.

The project holds a `locustfile.py`:

```python
from locust import HttpUser, between, task


class Visitor(HttpUser):
    wait_time = between(0.5, 1.5)

    @task
    def home(self):
        self.client.get("/")
```

One piece per machine you want sending load (here three):

```sh
C='export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"; TARGET=https://staging.your-site.example; uvx locust -f locustfile.py --headless -u 50 -r 10 -t 2m --host "$TARGET" --csv "$SPAREPOOL_OUT/run" --only-summary'
sparepool submit --ship --cwd . --direct --os darwin --name load-test --need-gb 1 --full-speed --cmd "$C" --cmd "$C" --cmd "$C" --wait --results ./out
```

- `--full-speed` sends the pieces only to machines whose owner is away, so the
  load is not shaped by someone's video call.
- Each piece's `run_stats.csv` comes back in `./out`. Add the "Aggregated"
  rows up for the total.
- sparepool does not yet start pieces at the same moment, or put one on each
  machine: with few machines that have room, pieces may share one or run one after
  another. Check `sparepool status JOB` for where each ran.
- Each lending machine needs [uv](https://docs.astral.sh/uv/) (`uvx` runs
  locust without installing it).

## k6

**Not run here:** k6 was not installed on the test Mac.

```javascript
// script.js
import http from "k6/http";
import { sleep } from "k6";

export const options = { vus: 10, duration: "30s" };

export default function () {
  http.get(__ENV.TARGET);
  sleep(1);
}
```

```sh
C='export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"; k6 run -e TARGET=https://staging.your-site.example --summary-export "$SPAREPOOL_OUT/summary.json" script.js'
sparepool submit --ship --cwd . --direct --os darwin --name k6 --need-gb 1 --full-speed --cmd "$C" --cmd "$C" --wait --results ./out
```

Install k6 on each lending Mac: `brew install k6`.
