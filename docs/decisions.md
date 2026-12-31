# Why it is built this way

Each choice, what else was possible, and what the choice costs.

| Choice | Instead of | Why | What it costs |
|---|---|---|---|
| DuckDB, one file | PostgreSQL, or a cloud warehouse | One analyst, under 10,000 isolates, no server to look after. The SQL would move to a bigger database with small changes | One writer at a time |
| Each accepted file is a full snapshot that replaces older records | Adding only the new rows | NCBI corrects old records. Adding rows would keep the wrong version forever | A bad file could erase good data, so files that shrink a lot are held for a person |
| Hold a suspicious file, quarantine a broken one | One "failed" pile | They need different actions. A broken file is downloaded again. A suspicious file might be right, so a person decides | One more status to learn |
| Load inside one transaction | Loading table by table | If it stops halfway, nothing has changed. Half a load looks fine and is wrong | Nothing at this size |
| Fingerprint of the content (SHA-256) | Trusting the file name | People rename and re-download files. The content does not lie | A few milliseconds per file |
| Wilson 95% range | The plain "p plus or minus" formula | The plain formula breaks for small samples and for shares near 0% or 100%, which is where this data often sits | A slightly longer explanation |
| Years with under 30 isolates are drawn hollow and never ranked | Hiding them | Hiding data makes people suspicious. Showing it as weak is honest | A busier chart |
| Compute tables when the dashboard opens | A separate build step | One less thing to forget, and the numbers can never be older than the data | Would be too slow for very large data |

## What I would change at 100 times the size

Load only changed records using the record hash that is already stored, build the result tables on a schedule instead of
when the page opens, and move from one DuckDB file to a warehouse that allows many writers.
