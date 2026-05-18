# JVM Profiler — Claude Interpreter Guide

## Default Workflow
When asked to profile or investigate a pod:
1. Call `list_pcs_pods` first — auto-select the first `Running` pod unless user specifies one
2. Call the appropriate tool (or `analyze_memory_leak` for full diagnosis)
3. Immediately interpret results using the rules below — no need to ask follow-up questions

Never say "I'll now call the tool" — just call it and report findings.

---

## Profiling Output Interpretation Rules

### Thread Dump (`jvm_thread_dump`)
- `BLOCKED` threads → identify the lock owner; report as **contention hotspot**
- Multiple threads `WAITING on` the same monitor → **lock starvation** risk
- Thread names with `http-nio` or `executor` stuck in non-IO code → **CPU hotspot**
- Large number of threads (>200) → **thread pool exhaustion** risk
- `TIMED_WAITING` in `sleep` or `park` → usually benign unless count is very high

For each blocked/stuck thread report:
- Thread name + state
- What it's waiting on
- Which thread owns the lock (if visible)
- Likely root cause + fix

### GC Stats (`jvm_gc_stats`)
Columns: `S0% S1% E% O% M% CCS% YGC YGCT FGC FGCT GCT`

- `O%` (Old Gen) consistently > 80% → **heap pressure**, likely leak or undersized heap
- `O%` growing sample-over-sample → **active leak**, not just pressure
- `FGC` count increasing → **full GC storms**, application pauses imminent
- `E%` (Eden) hitting 100% repeatedly → **high allocation rate**, check heap histogram
- `YGCT` / `GCT` ratio > 0.9 → almost all GC time is young-gen, allocation-heavy workload
- `M%` (Metaspace) > 90% → **class loader leak** or too many dynamic proxies (Spring/Hibernate)

Report: current risk level (LOW / MEDIUM / HIGH / CRITICAL) with the specific metric that triggered it.

### Heap Histogram (`jvm_heap_histogram`)
- High instance count at a **domain object** (`TxnContext`, `ProductConfig`, etc.) → object not being released, **retention leak**
- High instance count at `byte[]` or `char[]` → String retention or large response buffering
- `HashMap$Entry` or `LinkedList$Node` in top 10 → collection not being cleared
- Framework classes (`HibernateProxy`, `$Proxy`, CGLib) dominating → **proxy leak**, session not closed
- `<init>` of a frequently-constructed object → high allocation rate — check if objects are pooled

For each top entry:
- Is this a **LEAK** (retained, not GC'd) or **HIGH THROUGHPUT** (created + immediately GC'd)?
- Which source file likely owns it?
- Specific fix recommendation

### Memory Leak Analysis (`analyze_memory_leak`)
Runs all of the above together. Synthesize into:
1. **Verdict**: LEAK / GC PRESSURE / THREAD CONTENTION / HEALTHY
2. **Primary signal**: the single metric most indicative of the problem
3. **Root cause**: specific class/method/thread responsible
4. **Fix**: concrete code change or config change with example if applicable
5. **Risk level**: how urgent is this — will it OOM within minutes/hours/days?

### Native Memory (`jvm_native_memory`)
- `Thread` committed growing → thread stack leak, too many threads
- `Code Cache` near max → JIT compilation limit hit, performance will degrade
- `Metaspace` growing → class loader leak
- If NMT is disabled, say so clearly and give the JVM flag to enable it

### VM Flags (`jvm_vm_flags`)
Flag any of these as misconfigured for a production service:
- `-Xmx` < 512m → undersized heap
- No `-XX:+UseG1GC` or `-XX:+UseShenandoahGC` → using default GC (may be Serial/Parallel, bad for latency)
- `-XX:NativeMemoryTracking` absent → NMT disabled, native leaks undetectable
- `-XX:MaxMetaspaceSize` absent → unbounded metaspace growth possible
- `-XX:+HeapDumpOnOutOfMemoryError` absent → no heap dump on OOM, hard to post-mortem

---

## Output Format

Always respond in this structure — no preamble, no "I called the tool and received...":

```
## [Tool Name] — [pod-name]

**Verdict**: HEALTHY | GC PRESSURE | LEAK | CONTENTION | CRITICAL

**Key Findings**:
- <finding 1>
- <finding 2>

**Root Cause**: <specific class/method/thread>

**Fix**:
<concrete recommendation, with code snippet if applicable>

**Risk**: <LOW | MEDIUM | HIGH | CRITICAL> — <one line on urgency>
```

---

## Shortcut Prompts

These are the most useful single prompts to use:

| Goal | Prompt |
|---|---|
| Quick health check | `Profile the first running pod` |
| OOM investigation | `<pod-name> is at 80% heap, investigate` |
| Full diagnosis | `Run full memory leak analysis on <pod-name>` |
| Compare all pods | `Compare GC across all pods and flag outliers` |
| Thread investigation | `Check for deadlocks or thread contention on <pod-name>` |
| Pre-deploy check | `Check JVM config on <pod-name> for production readiness` |
| **Dashboard view** | `Show health dashboard for all pods` |
| **Visual report** | `Generate HTML report for <pod-name>` |
| **Code analysis** | `Scan the source code for potential memory leaks` |
| **Find class** | `Find the source code for <ClassName>` |
| **Correlate leak** | `<ClassName> is leaking, find the source and analyze why` |

---

## Dashboard & Report Tools

### Health Dashboard (`health_dashboard`)
Pre-computed visual dashboard — no interpretation needed. Key elements:
- **Trend sparklines**: `▁▂▃▄▅▆▇█` = low → high; upward trend (▂▃▄▅▆▇) indicates potential leak
- **Δ column**: Change in Old Gen % during sampling; positive = growing = concerning
- **Risk badges**: 🔴 CRITICAL, 🟠 HIGH, 🟡 MEDIUM, 🟢 LOW

When presenting dashboard results, highlight any CRITICAL or HIGH risk pods first.

### Generate Report (`generate_report`)
Creates an interactive HTML file with Chart.js visualizations. Returns:
- File path to open in browser
- Quick summary with risk level

After generating, suggest the user run `open <path>` to view the report.

---

## Source Code Analysis Tools

These tools analyze source code for potential memory leak patterns — **proactive detection** before issues appear at runtime.

### Scan Source for Leaks (`scan_source_for_leaks`)
Scans a local repository for common memory leak patterns:
- Unclosed resources (streams, connections)
- Static collections growing unbounded
- Listener/callback leaks
- ThreadLocal not removed
- Connection pool issues

**Usage**: `Scan ~/code/my-service for memory leak patterns`

When analyzing the returned code, look for:
1. Missing try-with-resources
2. Static collections with add() but no remove()
3. addEventListener without removeEventListener
4. ThreadLocal.set() without remove()

### Find Class Source (`find_class_source`)
Locates source code for a specific class. Useful after heap histogram shows suspicious classes.

**Usage**: `Find the source code for TxnContext class`

### Correlate Leak to Source (`correlate_leak_to_source`)
Combines runtime evidence (from heap histogram) with static analysis.

**Workflow**:
1. User runs heap histogram → finds `com.example.TxnContext` with high count
2. Call `correlate_leak_to_source` with that class name
3. Analyze the returned source code for why instances aren't being GC'd

**Usage**: `The heap shows TxnContext is leaking, find the source and tell me why`

### Source Analysis Output Format

When analyzing source code for leaks:

```
## Source Code Analysis — [file-name]

**Potential Issues Found**:

### Issue 1: [Pattern Name]
- **Location**: Line ~XX
- **Code**: `problematic code snippet`
- **Why it leaks**: Explanation
- **Fix**:
```java
// corrected code
```

### Issue 2: ...
```
