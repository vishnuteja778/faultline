| Method | Top-1 | 95% interval | Top-3 |
|---|---|---|---|
| newest-deploy | 50/94 (53%) | 43% to 63% | 87/94 (93%) |
| loudest | 60/94 (64%) | 54% to 73% | 80/94 (85%) |
| blame-graph | 93/94 (99%) | 94% to 100% | 94/94 (100%) |

Top-1 by fault type:

| Fault | newest-deploy | loudest | blame-graph |
|---|---|---|---|
| bad_endpoint | 12/15 | 9/15 | 15/15 |
| blocked_loop | 3/6 | 4/6 | 6/6 |
| crash | 7/15 | 15/15 | 15/15 |
| errors | 3/15 | 4/15 | 14/15 |
| latency | 4/15 | 15/15 | 15/15 |
| memory_leak | 8/13 | 12/13 | 13/13 |
| tight_timeout | 13/15 | 1/15 | 15/15 |
