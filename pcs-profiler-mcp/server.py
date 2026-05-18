#!/usr/bin/env python3
"""
MCP Server: JVM Profiler for Kubernetes Pods

Diagnoses JVM health issues in Kubernetes pods via jcmd and jstat.

Capabilities:
  - Memory leak detection via heap analysis
  - GC pressure monitoring with trend visualization
  - Thread contention and deadlock detection
  - Visual dashboards with risk scoring
  - HTML reports with actionable recommendations
"""

import asyncio
import json
import os
import subprocess
from datetime import datetime

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

app = Server("jvm-profiler")

KUBECONFIG = os.environ.get(
    "KUBECONFIG",
    os.path.expanduser(
#         "~/Downloads/developer@mse-commerce-productcatalogservice-usw2-qal"
        "~/Downloads/developer@billingcomm-gtmservice-usw2-qal"
    ),
)
DEFAULT_NAMESPACE = os.environ.get(
    "K8S_NAMESPACE",
    # "mse-commerce-productcatalogservice-usw2-qal"  # PCS namespace
    "billingcomm-gtmservice-usw2-qal"  # GTM namespace (active)
)
DEFAULT_CONTAINER = os.environ.get("K8S_CONTAINER", "app")
# JVM_PID = "1"          # service.jar always runs as PID 1 for product-catalog-service
JVM_PID = "7"          # service.jar always runs as PID 7 for gtm-service
# JCMD = "/usr/bin/jcmd"  # PCS repo
JCMD = "/usr/lib/jvm/amazon-corretto-21.0.8.9.1-linux-x64/bin/jcmd"  # GTM repo
# JSTAT = "jstat"  # PCS repo (jstat is on $PATH)
JSTAT = "/usr/lib/jvm/amazon-corretto-21.0.8.9.1-linux-x64/bin/jstat"  # GTM repo
POD_FILTER = os.environ.get(
    "POD_FILTER",
    # "product-catalog-service"  # PCS pods
    "gtm"  # GTM pods (active)
)

# Source code analysis configuration
DEFAULT_SOURCE_REPO = os.environ.get(
    "SOURCE_REPO",
    # os.path.expanduser("/Users/dzutshi/Documents/Projects/PCS-resourceProvider/product-catalog-service")  # PCS repo
    os.path.expanduser("/Users/dzutshi/Documents/Projects/gtm-service")  # GTM repo (active)
)


# ── shell helpers ─────────────────────────────────────────────────────────────

def run(cmd: list[str], timeout: int = 60) -> dict:
    # Ensure Homebrew bin is in PATH so kubectl is found when MCP runs as subprocess
    existing_path = os.environ.get("PATH", "")
    extra = "/opt/homebrew/bin:/usr/local/bin"
    merged_path = f"{extra}:{existing_path}" if existing_path else extra
    env = {**os.environ, "KUBECONFIG": KUBECONFIG, "PATH": merged_path}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, env=env)
        return {"stdout": r.stdout.strip(), "stderr": r.stderr.strip(),
                "returncode": r.returncode}
    except subprocess.TimeoutExpired:
        return {"stdout": "", "stderr": f"Timed out after {timeout}s",
                "returncode": -1}


def kexec(pod: str, cmd: str, namespace: str = DEFAULT_NAMESPACE,
          container: str = DEFAULT_CONTAINER, timeout: int = 60) -> dict:
    """kubectl exec into the app container and run a shell command string."""
    return run(
        ["kubectl", "exec", pod, "-n", namespace, "-c", container,
         "--", "sh", "-c", cmd],
        timeout=timeout,
    )


def jcmd(pod: str, subcmd: str, namespace: str = DEFAULT_NAMESPACE) -> dict:
    return kexec(pod, f"{JCMD} {JVM_PID} {subcmd}", namespace=namespace,
                 timeout=90)


def out(result: dict) -> str:
    return result["stdout"] or result["stderr"] or "(no output)"


# ── analysis helpers ──────────────────────────────────────────────────────────

def sparkline(values: list[float], width: int = 10) -> str:
    """Generate ASCII sparkline from numeric values."""
    if not values:
        return "?"
    blocks = "▁▂▃▄▅▆▇█"
    min_v, max_v = min(values), max(values)
    if max_v == min_v:
        return blocks[4] * min(len(values), width)
    scaled = [int((v - min_v) / (max_v - min_v) * 7) for v in values[-width:]]
    return "".join(blocks[s] for s in scaled)


def parse_gcutil(output: str) -> dict:
    """Parse jstat -gcutil output into structured data with trends."""
    lines = output.strip().split("\n")
    # Find data lines (skip header)
    data_lines = [l for l in lines if l and not l.strip().startswith("S0")]

    samples = []
    for line in data_lines:
        parts = line.split()
        if len(parts) >= 10:
            try:
                def to_float(v):
                    return 0.0 if v == "-" else float(v)
                samples.append({
                    "s0": to_float(parts[0]),
                    "s1": to_float(parts[1]),
                    "eden": to_float(parts[2]),
                    "old": to_float(parts[3]),
                    "meta": to_float(parts[4]),
                    "ygc": int(parts[6]),
                    "ygct": float(parts[7]),
                    "fgc": int(parts[8]),
                    "fgct": float(parts[9]),
                })
            except (ValueError, IndexError):
                continue

    if not samples:
        return {"error": "No valid samples parsed"}

    old_values = [s["old"] for s in samples]
    eden_values = [s["eden"] for s in samples]

    old_current = samples[-1]["old"]
    old_delta = samples[-1]["old"] - samples[0]["old"] if len(samples) > 1 else 0

    # Determine risk level
    if old_current > 90 or (old_delta > 10 and old_current > 70):
        risk = "CRITICAL"
    elif old_current > 80 or old_delta > 15:
        risk = "HIGH"
    elif old_current > 60 or old_delta > 5:
        risk = "MEDIUM"
    else:
        risk = "LOW"

    return {
        "samples": samples,
        "old_current": old_current,
        "old_delta": old_delta,
        "old_trend": sparkline(old_values),
        "eden_trend": sparkline(eden_values),
        "fgc_count": samples[-1]["fgc"],
        "ygc_count": samples[-1]["ygc"],
        "risk": risk,
    }


def risk_emoji(risk: str) -> str:
    return {"CRITICAL": "🔴", "HIGH": "🟠", "MEDIUM": "🟡", "LOW": "🟢"}.get(risk, "⚪")


def generate_recommendations(gc_data: dict, thread_count: int, blocked_count: int,
                              histogram_output: str, flags_output: str) -> list[dict]:
    """Generate actionable recommendations based on JVM metrics."""
    recommendations = []

    old_pct = gc_data.get("old_current", 0)
    old_delta = gc_data.get("old_delta", 0)
    fgc = gc_data.get("fgc_count", 0)
    meta_pct = gc_data.get("samples", [{}])[-1].get("meta", 0) if gc_data.get("samples") else 0

    # Memory recommendations
    if old_pct > 90:
        recommendations.append({
            "severity": "critical",
            "title": "Heap Nearly Exhausted",
            "description": f"Old Gen at {old_pct:.1f}% — OOM crash is imminent.",
            "action": "Restart the pod immediately, then investigate memory leak.",
            "command": "kubectl rollout restart deployment/product-catalog-service"
        })
    elif old_pct > 80:
        recommendations.append({
            "severity": "high",
            "title": "High Heap Pressure",
            "description": f"Old Gen at {old_pct:.1f}% — application under memory stress.",
            "action": "Increase heap size or investigate memory retention.",
            "command": "-Xmx4g (or higher based on available memory)"
        })

    if old_delta > 10:
        recommendations.append({
            "severity": "high",
            "title": "Active Memory Leak Detected",
            "description": f"Old Gen grew {old_delta:+.1f}% during {len(gc_data.get('samples', []))}s sampling.",
            "action": "Check heap histogram for accumulating objects. Look for unclosed connections, growing caches, or event listener leaks.",
            "command": "jcmd 1 GC.class_histogram | head -30"
        })
    elif old_delta > 5:
        recommendations.append({
            "severity": "medium",
            "title": "Memory Trending Upward",
            "description": f"Old Gen grew {old_delta:+.1f}% — may indicate slow leak.",
            "action": "Monitor over longer period. If trend continues, investigate retention.",
            "command": None
        })

    # GC recommendations
    if fgc > 20:
        recommendations.append({
            "severity": "high",
            "title": "Excessive Full GCs",
            "description": f"{fgc} Full GCs detected — application experiencing long pauses.",
            "action": "Increase heap size or tune GC. Consider switching to G1GC or ZGC.",
            "command": "-XX:+UseG1GC -XX:MaxGCPauseMillis=200"
        })

    # Thread recommendations
    if blocked_count > 10:
        recommendations.append({
            "severity": "high",
            "title": "Thread Contention",
            "description": f"{blocked_count} threads in BLOCKED state — lock contention issue.",
            "action": "Check thread dump for lock owners. Look for synchronized blocks or connection pool exhaustion.",
            "command": "jcmd 1 Thread.print -l | grep -A5 BLOCKED"
        })
    elif blocked_count > 5:
        recommendations.append({
            "severity": "medium",
            "title": "Some Thread Blocking",
            "description": f"{blocked_count} blocked threads — may indicate resource contention.",
            "action": "Review thread dump during peak load.",
            "command": None
        })

    if thread_count > 300:
        recommendations.append({
            "severity": "high",
            "title": "Thread Pool Exhaustion Risk",
            "description": f"{thread_count} threads — approaching typical OS limits.",
            "action": "Check for thread leaks. Ensure executors are bounded and tasks complete.",
            "command": None
        })
    elif thread_count > 200:
        recommendations.append({
            "severity": "medium",
            "title": "High Thread Count",
            "description": f"{thread_count} threads — higher than typical for a web service.",
            "action": "Review thread pool configurations and async task handling.",
            "command": None
        })

    # Metaspace recommendations
    if meta_pct > 90:
        recommendations.append({
            "severity": "high",
            "title": "Metaspace Nearly Full",
            "description": f"Metaspace at {meta_pct:.1f}% — class loader leak likely.",
            "action": "Check for excessive dynamic proxies, repeated class loading, or Spring context refreshes.",
            "command": "-XX:MaxMetaspaceSize=512m (set explicit limit)"
        })

    # JVM flags recommendations
    if "-XX:+HeapDumpOnOutOfMemoryError" not in flags_output:
        recommendations.append({
            "severity": "medium",
            "title": "No Heap Dump on OOM",
            "description": "JVM won't generate heap dump on OutOfMemoryError.",
            "action": "Add flag to enable post-mortem analysis.",
            "command": "-XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=/tmp"
        })

    if "NativeMemoryTracking" not in flags_output:
        recommendations.append({
            "severity": "low",
            "title": "Native Memory Tracking Disabled",
            "description": "Cannot detect native memory leaks (threads, JNI, code cache).",
            "action": "Enable NMT for better diagnostics (adds ~5% overhead).",
            "command": "-XX:NativeMemoryTracking=summary"
        })

    # Heap histogram recommendations
    if "HashMap$Node" in histogram_output or "LinkedList$Node" in histogram_output:
        recommendations.append({
            "severity": "medium",
            "title": "Large Collections in Heap",
            "description": "HashMap or LinkedList nodes dominating heap — possible unbounded cache.",
            "action": "Review caches for size limits and TTL. Check for maps used as caches without eviction.",
            "command": None
        })

    # If nothing found, add healthy status
    if not recommendations:
        recommendations.append({
            "severity": "healthy",
            "title": "JVM Appears Healthy",
            "description": "No concerning patterns detected in current snapshot.",
            "action": "Continue monitoring. Consider periodic snapshots during peak load.",
            "command": None
        })

    return recommendations


# ── source code analysis helpers ──────────────────────────────────────────────

def find_java_files(repo_path: str, package_filter: str = None) -> list[str]:
    """Find all Java/Kotlin files in a repository."""
    import glob

    files = []
    for ext in ["java", "kt"]:
        pattern = os.path.join(repo_path, "**", f"*.{ext}")
        files.extend(glob.glob(pattern, recursive=True))

    # Filter by package if specified
    if package_filter:
        package_path = package_filter.replace(".", os.sep)
        files = [f for f in files if package_path in f]

    # Exclude test files for main analysis
    files = [f for f in files if "/test/" not in f and "/Test" not in f]

    return sorted(files)


def read_source_file(filepath: str) -> str:
    """Read a source file and return its contents."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return f"Error reading file: {e}"


def find_class_file(repo_path: str, class_name: str) -> str | None:
    """Find a source file by class name."""
    # Handle fully qualified names (com.example.MyClass -> MyClass)
    simple_name = class_name.split(".")[-1]

    # Also handle inner classes (MyClass$Inner -> MyClass)
    if "$" in simple_name:
        simple_name = simple_name.split("$")[0]

    for ext in ["java", "kt"]:
        import glob
        pattern = os.path.join(repo_path, "**", f"{simple_name}.{ext}")
        matches = glob.glob(pattern, recursive=True)
        if matches:
            # Prefer main over test
            main_files = [f for f in matches if "/test/" not in f.lower()]
            return main_files[0] if main_files else matches[0]

    return None


LEAK_PATTERNS_CONTEXT = """
Analyze the following Java/Kotlin source code for potential memory leak patterns.

Look for these common issues:

1. **Unclosed Resources**
   - InputStream, OutputStream, Connection, Statement not in try-with-resources
   - Missing close() calls in finally blocks

2. **Static Collections Growing Unbounded**
   - static List/Map/Set with add()/put() but no remove() or clear()
   - Caches without size limits or TTL

3. **Listener/Callback Leaks**
   - addEventListener() without removeEventListener()
   - Observer pattern registrations not cleaned up

4. **ThreadLocal Not Removed**
   - ThreadLocal.set() without ThreadLocal.remove()
   - Especially problematic in thread pools

5. **Inner Class References**
   - Non-static inner classes holding reference to outer class
   - Anonymous classes in long-lived contexts

6. **Connection Pool Issues**
   - Connections obtained but not returned to pool
   - Missing connection.close() in finally/catch

7. **StringBuilder/StringBuffer in Loops**
   - Appending in loops without clearing

8. **Event Bus / Message Queue**
   - Subscribers not unsubscribed
   - Messages accumulating without consumption

For each issue found, report:
- File and line number (approximate)
- The problematic code pattern
- Why it causes a leak
- Specific fix recommendation with code example
"""


# ── tool list ─────────────────────────────────────────────────────────────────

@app.list_tools()
async def list_tools() -> list[Tool]:
    def mk(name, desc, props, required):
        return Tool(name=name, description=desc,
                    inputSchema={"type": "object", "properties": props,
                                 "required": required})

    pod_props = {
        "pod":       {"type": "string", "description": "Full pod name"},
        "namespace": {"type": "string", "description": "K8s namespace",
                      "default": DEFAULT_NAMESPACE},
    }

    return [
        mk("list_pods",
           "List all service pods with their status and age.",
           {"namespace": {"type": "string", "default": DEFAULT_NAMESPACE}},
           []),

        mk("jvm_thread_dump",
           "Live thread dump via jcmd Thread.print. Use to detect deadlocks, "
           "thread contention, or runaway threads.",
           pod_props, ["pod"]),

        mk("jvm_gc_stats",
           "GC statistics via jstat (10 samples, 1s interval). Shows heap "
           "usage across Eden/Survivor/Old/Metaspace and GC frequency.",
           {**pod_props,
            "samples": {"type": "integer", "default": 10,
                        "description": "Number of 1-second samples"}},
           ["pod"]),

        mk("jvm_heap_histogram",
           "Live heap object histogram via jcmd GC.class_histogram. Shows "
           "top N classes by instance count and retained bytes — no heap dump.",
           {**pod_props,
            "top_n": {"type": "integer", "default": 40}},
           ["pod"]),

        mk("jvm_heap_info",
           "Quick heap summary (used/committed/max for each generation).",
           pod_props, ["pod"]),

        mk("jvm_vm_flags",
           "Print all active JVM flags (heap sizes, GC algorithm, pause "
           "targets, NMT status, etc.).",
           pod_props, ["pod"]),

        mk("jvm_native_memory",
           "Native Memory Tracking summary: heap, metaspace, code cache, "
           "thread stacks, internal. Requires -XX:NativeMemoryTracking=summary.",
           pod_props, ["pod"]),

        mk("jvm_system_props",
           "Dump all JVM system properties (spring profiles, classpath hints, "
           "timezone, etc.).",
           pod_props, ["pod"]),

        mk("analyze_memory_leak",
           "Autonomous multi-step analysis: GC stats + heap histogram + heap "
           "info + NMT + thread dump. Returns all raw data for Claude to "
           "diagnose memory/resource leak patterns.",
           pod_props, ["pod"]),

        mk("compare_pods_gc",
           "Run jstat GC stats across ALL running PCS pods and return a "
           "side-by-side comparison to spot outliers.",
           {"namespace": {"type": "string", "default": DEFAULT_NAMESPACE},
            "samples":   {"type": "integer", "default": 5}},
           []),

        mk("health_dashboard",
           "Visual dashboard showing all pods with risk scores, heap trends "
           "(sparklines), thread counts, and color-coded status. Quick triage view.",
           {"namespace": {"type": "string", "default": DEFAULT_NAMESPACE},
            "samples":   {"type": "integer", "default": 5,
                         "description": "GC samples per pod (more = slower but more accurate)"}},
           []),

        mk("generate_report",
           "Generate an interactive HTML report with charts for a pod. "
           "Opens in browser or returns file path.",
           {**pod_props,
            "output_path": {"type": "string", "default": "/tmp/jvm-report.html"},
            "samples":     {"type": "integer", "default": 15}},
           ["pod"]),

        # ── Source Code Analysis Tools ──────────────────────────────────────
        mk("scan_source_for_leaks",
           "Scan Java/Kotlin source code for potential memory leak patterns. "
           "Analyzes static code for unclosed resources, unbounded collections, "
           "listener leaks, ThreadLocal issues, and more.",
           {"repo_path": {"type": "string",
                         "default": DEFAULT_SOURCE_REPO,
                         "description": "Path to source repository"},
            "package_filter": {"type": "string",
                              "description": "Filter to specific package, e.g. com.example.service"},
            "max_files": {"type": "integer", "default": 20,
                         "description": "Maximum number of files to analyze"}},
           []),

        mk("find_class_source",
           "Find and return source code for a specific class. Useful for "
           "investigating classes found in heap histogram.",
           {"class_name": {"type": "string",
                          "description": "Class name (simple or fully qualified, e.g. TxnContext or com.example.TxnContext)"},
            "repo_path": {"type": "string",
                         "default": DEFAULT_SOURCE_REPO,
                         "description": "Path to source repository"}},
           ["class_name"]),

        mk("correlate_leak_to_source",
           "Given a class name from heap histogram, find its source and analyze "
           "for leak patterns. Combines runtime evidence with static analysis.",
           {"class_name": {"type": "string",
                          "description": "Leaking class from heap histogram"},
            "repo_path": {"type": "string",
                         "default": DEFAULT_SOURCE_REPO},
            "context": {"type": "string",
                       "description": "Additional context about the leak (e.g. 'high instance count', 'growing over time')"}},
           ["class_name"]),
    ]


# ── tool handlers ─────────────────────────────────────────────────────────────

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    ns  = arguments.get("namespace", DEFAULT_NAMESPACE)
    pod = arguments.get("pod", "")

    # ── list_pods ────────────────────────────────────────────────────────
    if name == "list_pods":
        r = run(["kubectl", "get", "pods", "-n", ns, "-o", "wide"])
        lines = [l for l in out(r).splitlines()
                 if POD_FILTER in l or l.startswith("NAME")]
        return [TextContent(type="text", text="\n".join(lines))]

    # ── jvm_thread_dump ────────────────────────────────────────────────────
    elif name == "jvm_thread_dump":
        r = jcmd(pod, "Thread.print -l", ns)
        return [TextContent(type="text", text=out(r))]

    # ── jvm_gc_stats ───────────────────────────────────────────────────────
    elif name == "jvm_gc_stats":
        samples = arguments.get("samples", 10)
        r = kexec(pod, f"{JSTAT} -gcutil {JVM_PID} 1000 {samples}", ns,
                  timeout=samples + 30)
        annotated = (
            f"jstat -gcutil  ({samples} samples @ 1s)\n\n"
            f"{out(r)}\n\n"
            "Columns: S0%=Survivor0  S1%=Survivor1  E%=Eden  O%=OldGen  "
            "M%=Metaspace  CCS%=CompressedClassSpace\n"
            "YGC=YoungGCCount  YGCT=YoungGCTime  FGC=FullGCCount  "
            "FGCT=FullGCTime  GCT=TotalGCTime"
        )
        return [TextContent(type="text", text=annotated)]

    # ── jvm_heap_histogram ───────────────────────────────────────────────���─
    elif name == "jvm_heap_histogram":
        top_n = arguments.get("top_n", 40)
        r = jcmd(pod, f"GC.class_histogram | head -{top_n + 4}", ns)
        return [TextContent(type="text", text=out(r))]

    # ── jvm_heap_info ──────────────────────────────────────────────────────
    elif name == "jvm_heap_info":
        r = jcmd(pod, "GC.heap_info", ns)
        return [TextContent(type="text", text=out(r))]

    # ── jvm_vm_flags ───────────────────────────────────────────────────────
    elif name == "jvm_vm_flags":
        r = jcmd(pod, "VM.flags", ns)
        return [TextContent(type="text", text=out(r))]

    # ── jvm_native_memory ──────────────────────────────────────────────────
    elif name == "jvm_native_memory":
        r = jcmd(pod, "VM.native_memory summary", ns)
        text = out(r)
        if "not enabled" in text.lower():
            text += (
                "\n\n⚠️  NMT is disabled. Add this to JVM startup args in "
                "entry.sh to enable it:\n"
                "   -XX:NativeMemoryTracking=summary\n"
                "Then restart the pod. NMT adds ~5-10% overhead."
            )
        return [TextContent(type="text", text=text)]

    # ── jvm_system_props ───────────────────────────────────────────────────
    elif name == "jvm_system_props":
        r = jcmd(pod, "VM.system_properties", ns)
        return [TextContent(type="text", text=out(r))]

    # ── analyze_memory_leak ────────────────────────────────────────────────
    elif name == "analyze_memory_leak":
        results = {}

        # Run all probes; don't abort on individual failures
        steps = [
            ("heap_info",      lambda: jcmd(pod, "GC.heap_info", ns)),
            ("gc_stats_10s",   lambda: kexec(pod, f"{JSTAT} -gcutil {JVM_PID} 1000 10",
                                              ns, timeout=45)),
            ("heap_histogram", lambda: jcmd(pod, "GC.class_histogram | head -60", ns)),
            ("native_memory",  lambda: jcmd(pod, "VM.native_memory summary", ns)),
            ("thread_dump",    lambda: jcmd(pod, "Thread.print -l", ns)),
            ("vm_flags",       lambda: jcmd(pod, "VM.flags", ns)),
        ]

        for key, fn in steps:
            try:
                results[key] = out(fn())
            except Exception as e:
                results[key] = f"ERROR: {e}"

        report = (
            f"=== AUTONOMOUS MEMORY LEAK ANALYSIS ===\n"
            f"Pod: {pod}  |  Container: {DEFAULT_CONTAINER}  |  JVM PID: {JVM_PID}\n\n"
            + json.dumps(results, indent=2)
        )
        return [TextContent(type="text", text=report)]

    # ── compare_pods_gc ────────────────────────────────────────────────────
    elif name == "compare_pods_gc":
        samples = arguments.get("samples", 5)
        pods_r = run(["kubectl", "get", "pods", "-n", ns,
                      "-o", "jsonpath={.items[*].metadata.name}"])
        all_pods = [p for p in pods_r["stdout"].split()
                    if POD_FILTER in p]

        if not all_pods:
            return [TextContent(type="text",
                                text="No product-catalog-service pods found.")]

        comparison = {}
        for p in all_pods:
            r = kexec(p, f"{JSTAT} -gcutil {JVM_PID} 1000 {samples}",
                      ns, timeout=samples + 30)
            comparison[p] = out(r)

        return [TextContent(type="text",
                            text=json.dumps(comparison, indent=2))]

    # ── health_dashboard ────────────────────────────────────────────────────
    elif name == "health_dashboard":
        samples = arguments.get("samples", 5)
        pods_r = run(["kubectl", "get", "pods", "-n", ns,
                      "-o", "jsonpath={.items[*].metadata.name}"])
        all_pods = [p for p in pods_r["stdout"].split() if POD_FILTER in p]

        if not all_pods:
            return [TextContent(type="text",
                                text="No product-catalog-service pods found.")]

        # Build dashboard
        lines = [
            "## Pod Health Dashboard",
            f"**Namespace**: `{ns}` | **Pods**: {len(all_pods)} | "
            f"**Time**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "| Pod | Old% | Trend | Δ | FGC | Threads | Risk |",
            "|-----|------|-------|---|-----|---------|------|",
        ]

        pod_risks = []
        for p in all_pods:
            # GC stats
            gc_r = kexec(p, f"{JSTAT} -gcutil {JVM_PID} 1000 {samples}",
                         ns, timeout=samples + 15)
            gc_data = parse_gcutil(gc_r["stdout"])

            # Thread count (rough estimate from thread names)
            thread_r = jcmd(p, "Thread.print", ns)
            thread_count = thread_r["stdout"].count('"') // 2

            # Shorten pod name for display
            short_name = p[-25:] if len(p) > 25 else p

            risk = gc_data.get("risk", "?")
            old_pct = gc_data.get("old_current", 0)
            old_delta = gc_data.get("old_delta", 0)
            delta_str = f"+{old_delta:.1f}" if old_delta > 0 else f"{old_delta:.1f}"

            lines.append(
                f"| `{short_name}` | {old_pct:.1f}% | "
                f"{gc_data.get('old_trend', '?')} | {delta_str}% | "
                f"{gc_data.get('fgc_count', '?')} | {thread_count} | "
                f"{risk_emoji(risk)} **{risk}** |"
            )
            pod_risks.append((p, risk, old_pct))

        # Summary
        critical = [p for p, r, _ in pod_risks if r == "CRITICAL"]
        high = [p for p, r, _ in pod_risks if r == "HIGH"]

        lines.append("")
        if critical:
            lines.append(f"🚨 **CRITICAL**: {len(critical)} pod(s) need immediate attention")
            for p in critical:
                lines.append(f"   - `{p}`")
        if high:
            lines.append(f"⚠️  **HIGH RISK**: {len(high)} pod(s) showing concerning trends")
        if not critical and not high:
            lines.append("✅ **All pods healthy** — no immediate concerns")

        lines.append("")
        lines.append("*Trend legend: ▁▂▃▄▅▆▇█ = low→high | Upward trend = potential leak*")

        return [TextContent(type="text", text="\n".join(lines))]

    # ── generate_report ─────────────────────────────────────────────────────
    elif name == "generate_report":
        output_path = arguments.get("output_path", "/tmp/jvm-report.html")
        samples = arguments.get("samples", 15)

        # Collect data
        gc_r = kexec(pod, f"{JSTAT} -gcutil {JVM_PID} 1000 {samples}",
                     ns, timeout=samples + 30)
        gc_data = parse_gcutil(gc_r["stdout"])

        heap_r = jcmd(pod, "GC.heap_info", ns)
        histogram_r = jcmd(pod, "GC.class_histogram | head -25", ns)
        flags_r = jcmd(pod, "VM.flags", ns)
        thread_r = jcmd(pod, "Thread.print", ns)

        thread_count = thread_r["stdout"].count('"') // 2
        blocked_count = thread_r["stdout"].count("BLOCKED")
        waiting_count = thread_r["stdout"].count("WAITING")

        # Extract data for charts
        gc_samples = gc_data.get("samples", [])
        old_values = [s["old"] for s in gc_samples]
        eden_values = [s["eden"] for s in gc_samples]
        meta_values = [s["meta"] for s in gc_samples]
        labels = list(range(1, len(gc_samples) + 1))

        risk = gc_data.get("risk", "UNKNOWN")
        risk_color = {"CRITICAL": "#ff6b6b", "HIGH": "#ffa94d",
                      "MEDIUM": "#ffd43b", "LOW": "#51cf66"}.get(risk, "#aaa")

        # Generate recommendations
        recommendations = generate_recommendations(
            gc_data, thread_count, blocked_count,
            histogram_r["stdout"], flags_r["stdout"]
        )

        # Build recommendations HTML
        severity_colors = {
            "critical": "#ff6b6b",
            "high": "#ffa94d",
            "medium": "#ffd43b",
            "low": "#74c0fc",
            "healthy": "#51cf66"
        }
        severity_icons = {
            "critical": "🚨",
            "high": "⚠️",
            "medium": "💡",
            "low": "ℹ️",
            "healthy": "✅"
        }

        rec_html_items = []
        for rec in recommendations:
            sev = rec["severity"]
            color = severity_colors.get(sev, "#888")
            icon = severity_icons.get(sev, "•")
            cmd_html = f'<code class="command">{rec["command"]}</code>' if rec.get("command") else ""
            rec_html_items.append(f'''
                <div class="recommendation" style="border-left: 4px solid {color};">
                    <div class="rec-header">
                        <span class="rec-icon">{icon}</span>
                        <span class="rec-title">{rec["title"]}</span>
                        <span class="rec-severity" style="background: {color};">{sev.upper()}</span>
                    </div>
                    <p class="rec-description">{rec["description"]}</p>
                    <p class="rec-action"><strong>Action:</strong> {rec["action"]}</p>
                    {cmd_html}
                </div>
            ''')
        recommendations_html = "\n".join(rec_html_items)

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>JVM Profiler Report: {pod}</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            color: #eee;
            min-height: 100vh;
            padding: 20px;
        }}
        .container {{ max-width: 1200px; margin: 0 auto; }}
        h1 {{ font-size: 1.8rem; margin-bottom: 5px; }}
        .subtitle {{ color: #888; margin-bottom: 20px; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 20px; }}
        .card {{
            background: rgba(255,255,255,0.05);
            border-radius: 12px;
            padding: 20px;
            backdrop-filter: blur(10px);
            border: 1px solid rgba(255,255,255,0.1);
        }}
        .card h2 {{ font-size: 1rem; color: #888; margin-bottom: 15px; text-transform: uppercase; letter-spacing: 1px; }}
        .risk-badge {{
            display: inline-block;
            padding: 8px 16px;
            border-radius: 20px;
            font-weight: bold;
            font-size: 1.2rem;
            background: {risk_color};
            color: #000;
        }}
        .metric {{ margin: 10px 0; }}
        .metric-label {{ color: #888; font-size: 0.85rem; }}
        .metric-value {{ font-size: 1.5rem; font-weight: bold; }}
        .chart-container {{ position: relative; height: 200px; }}
        pre {{
            background: rgba(0,0,0,0.3);
            padding: 15px;
            border-radius: 8px;
            overflow-x: auto;
            font-size: 0.8rem;
            max-height: 300px;
            overflow-y: auto;
        }}
        .stat-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; text-align: center; }}
        .stat-item {{ padding: 10px; background: rgba(0,0,0,0.2); border-radius: 8px; }}
        .trend {{ font-family: monospace; font-size: 1.2rem; letter-spacing: 2px; }}
        .recommendation {{
            background: rgba(0,0,0,0.2);
            border-radius: 8px;
            padding: 15px;
            margin: 10px 0;
        }}
        .rec-header {{
            display: flex;
            align-items: center;
            gap: 10px;
            margin-bottom: 10px;
        }}
        .rec-icon {{ font-size: 1.2rem; }}
        .rec-title {{ font-weight: bold; font-size: 1.1rem; flex-grow: 1; }}
        .rec-severity {{
            padding: 3px 10px;
            border-radius: 12px;
            font-size: 0.7rem;
            font-weight: bold;
            color: #000;
        }}
        .rec-description {{ color: #ccc; margin-bottom: 8px; }}
        .rec-action {{ color: #eee; margin-bottom: 8px; }}
        .command {{
            display: block;
            background: rgba(0,0,0,0.4);
            padding: 10px;
            border-radius: 6px;
            font-family: monospace;
            font-size: 0.85rem;
            color: #4ecdc4;
            margin-top: 8px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>JVM Profiler Report</h1>
        <p class="subtitle">
            Pod: <code>{pod}</code> |
            Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} |
            Samples: {samples}
        </p>

        <div class="grid">
            <div class="card">
                <h2>Overall Risk</h2>
                <span class="risk-badge">{risk}</span>
                <div class="metric" style="margin-top: 15px;">
                    <div class="metric-label">Old Gen Trend ({samples}s)</div>
                    <div class="trend">{gc_data.get('old_trend', '?')}</div>
                </div>
                <div class="metric">
                    <div class="metric-label">Delta</div>
                    <div class="metric-value">{gc_data.get('old_delta', 0):+.1f}%</div>
                </div>
            </div>

            <div class="card">
                <h2>Heap Usage</h2>
                <div class="stat-grid">
                    <div class="stat-item">
                        <div class="metric-label">Old Gen</div>
                        <div class="metric-value">{gc_data.get('old_current', 0):.1f}%</div>
                    </div>
                    <div class="stat-item">
                        <div class="metric-label">Eden</div>
                        <div class="metric-value">{gc_samples[-1]['eden'] if gc_samples else 0:.1f}%</div>
                    </div>
                    <div class="stat-item">
                        <div class="metric-label">Metaspace</div>
                        <div class="metric-value">{gc_samples[-1]['meta'] if gc_samples else 0:.1f}%</div>
                    </div>
                </div>
            </div>

            <div class="card">
                <h2>GC Activity</h2>
                <div class="stat-grid">
                    <div class="stat-item">
                        <div class="metric-label">Young GC</div>
                        <div class="metric-value">{gc_data.get('ygc_count', 0)}</div>
                    </div>
                    <div class="stat-item">
                        <div class="metric-label">Full GC</div>
                        <div class="metric-value">{gc_data.get('fgc_count', 0)}</div>
                    </div>
                    <div class="stat-item">
                        <div class="metric-label">Threads</div>
                        <div class="metric-value">{thread_count}</div>
                    </div>
                </div>
            </div>

            <div class="card">
                <h2>Thread States</h2>
                <div class="stat-grid">
                    <div class="stat-item">
                        <div class="metric-label">Total</div>
                        <div class="metric-value">{thread_count}</div>
                    </div>
                    <div class="stat-item">
                        <div class="metric-label">Blocked</div>
                        <div class="metric-value" style="color: {'#ff6b6b' if blocked_count > 5 else '#51cf66'}">{blocked_count}</div>
                    </div>
                    <div class="stat-item">
                        <div class="metric-label">Waiting</div>
                        <div class="metric-value">{waiting_count}</div>
                    </div>
                </div>
            </div>
        </div>

        <div class="grid" style="margin-top: 20px;">
            <div class="card" style="grid-column: span 2;">
                <h2>Heap Trend Over Time</h2>
                <div class="chart-container">
                    <canvas id="heapChart"></canvas>
                </div>
            </div>
        </div>

        <div class="card" style="margin-top: 20px;">
            <h2>🎯 Recommendations</h2>
            {recommendations_html}
        </div>

        <div class="grid" style="margin-top: 20px;">
            <div class="card">
                <h2>Top Heap Objects</h2>
                <pre>{histogram_r['stdout'][:2000]}</pre>
            </div>
            <div class="card">
                <h2>Heap Info</h2>
                <pre>{heap_r['stdout'][:1500]}</pre>
            </div>
        </div>

        <div class="card" style="margin-top: 20px;">
            <h2>JVM Flags</h2>
            <pre>{flags_r['stdout'][:2000]}</pre>
        </div>
    </div>

    <script>
        new Chart(document.getElementById('heapChart'), {{
            type: 'line',
            data: {{
                labels: {json.dumps(labels)},
                datasets: [
                    {{
                        label: 'Old Gen %',
                        data: {json.dumps(old_values)},
                        borderColor: '#ff6b6b',
                        backgroundColor: 'rgba(255, 107, 107, 0.1)',
                        fill: true,
                        tension: 0.3
                    }},
                    {{
                        label: 'Eden %',
                        data: {json.dumps(eden_values)},
                        borderColor: '#4ecdc4',
                        backgroundColor: 'rgba(78, 205, 196, 0.1)',
                        fill: true,
                        tension: 0.3
                    }},
                    {{
                        label: 'Metaspace %',
                        data: {json.dumps(meta_values)},
                        borderColor: '#a78bfa',
                        backgroundColor: 'rgba(167, 139, 250, 0.1)',
                        fill: true,
                        tension: 0.3
                    }}
                ]
            }},
            options: {{
                responsive: true,
                maintainAspectRatio: false,
                plugins: {{
                    legend: {{ labels: {{ color: '#eee' }} }}
                }},
                scales: {{
                    x: {{
                        title: {{ display: true, text: 'Sample (1s intervals)', color: '#888' }},
                        ticks: {{ color: '#888' }},
                        grid: {{ color: 'rgba(255,255,255,0.1)' }}
                    }},
                    y: {{
                        title: {{ display: true, text: 'Usage %', color: '#888' }},
                        min: 0,
                        max: 100,
                        ticks: {{ color: '#888' }},
                        grid: {{ color: 'rgba(255,255,255,0.1)' }}
                    }}
                }}
            }}
        }});
    </script>
</body>
</html>"""

        # Write report
        with open(output_path, "w") as f:
            f.write(html)

        # Build recommendations summary for text response
        top_recs = [r for r in recommendations if r["severity"] in ("critical", "high")][:3]
        if not top_recs:
            top_recs = recommendations[:2]

        rec_summary = "\n".join(
            f"- **{r['title']}**: {r['action']}" +
            (f"\n  ```{r['command']}```" if r.get('command') else "")
            for r in top_recs
        )

        return [TextContent(type="text",
                            text=f"📊 **Report generated**: `{output_path}`\n\n"
                                 f"Open in browser: `open {output_path}`\n\n"
                                 f"---\n\n"
                                 f"## Quick Summary\n\n"
                                 f"| Metric | Value |\n"
                                 f"|--------|-------|\n"
                                 f"| Risk | **{risk}** |\n"
                                 f"| Old Gen | {gc_data.get('old_current', 0):.1f}% ({gc_data.get('old_delta', 0):+.1f}% over {samples}s) |\n"
                                 f"| Threads | {thread_count} ({blocked_count} blocked) |\n"
                                 f"| Full GCs | {gc_data.get('fgc_count', 0)} |\n\n"
                                 f"---\n\n"
                                 f"## Top Recommendations\n\n"
                                 f"{rec_summary}")]

    # ── scan_source_for_leaks ───────────────────────────────────────────────
    elif name == "scan_source_for_leaks":
        repo_path = arguments.get("repo_path", DEFAULT_SOURCE_REPO)
        package_filter = arguments.get("package_filter")
        max_files = arguments.get("max_files", 20)

        if not os.path.exists(repo_path):
            return [TextContent(type="text",
                               text=f"❌ Repository path not found: `{repo_path}`\n\n"
                                    f"Please provide a valid path to the source repository.")]

        files = find_java_files(repo_path, package_filter)

        if not files:
            return [TextContent(type="text",
                               text=f"❌ No Java/Kotlin files found in `{repo_path}`\n\n"
                                    f"Make sure the path points to a valid source repository.")]

        # Limit files to analyze
        files_to_analyze = files[:max_files]

        # Build response with source code for Claude to analyze
        output_parts = [
            f"## Source Code Analysis Request\n\n"
            f"**Repository**: `{repo_path}`\n"
            f"**Files found**: {len(files)} (analyzing {len(files_to_analyze)})\n"
            f"**Package filter**: {package_filter or 'None'}\n\n"
            f"---\n\n"
            f"{LEAK_PATTERNS_CONTEXT}\n\n"
            f"---\n\n"
            f"## Source Files to Analyze\n\n"
        ]

        for filepath in files_to_analyze:
            relative_path = os.path.relpath(filepath, repo_path)
            content = read_source_file(filepath)

            # Truncate very large files
            if len(content) > 10000:
                content = content[:10000] + "\n\n... (truncated, file too large) ..."

            output_parts.append(f"### `{relative_path}`\n\n```java\n{content}\n```\n\n")

        return [TextContent(type="text", text="".join(output_parts))]

    # ── find_class_source ───────────────────────────────────────────────────
    elif name == "find_class_source":
        class_name = arguments.get("class_name", "")
        repo_path = arguments.get("repo_path", DEFAULT_SOURCE_REPO)

        if not os.path.exists(repo_path):
            return [TextContent(type="text",
                               text=f"❌ Repository path not found: `{repo_path}`")]

        filepath = find_class_file(repo_path, class_name)

        if not filepath:
            return [TextContent(type="text",
                               text=f"❌ Could not find source file for class `{class_name}` in `{repo_path}`\n\n"
                                    f"Searched for: `{class_name.split('.')[-1]}.java` and `.kt` files")]

        content = read_source_file(filepath)
        relative_path = os.path.relpath(filepath, repo_path)

        return [TextContent(type="text",
                           text=f"## Source Code: `{class_name}`\n\n"
                                f"**File**: `{relative_path}`\n\n"
                                f"```java\n{content}\n```")]

    # ── correlate_leak_to_source ────────────────────────────────────────────
    elif name == "correlate_leak_to_source":
        class_name = arguments.get("class_name", "")
        repo_path = arguments.get("repo_path", DEFAULT_SOURCE_REPO)
        context = arguments.get("context", "")

        if not os.path.exists(repo_path):
            return [TextContent(type="text",
                               text=f"❌ Repository path not found: `{repo_path}`")]

        filepath = find_class_file(repo_path, class_name)

        if not filepath:
            return [TextContent(type="text",
                               text=f"❌ Could not find source for `{class_name}`\n\n"
                                    f"The class may be from a third-party library or the repo path may be incorrect.")]

        content = read_source_file(filepath)
        relative_path = os.path.relpath(filepath, repo_path)

        analysis_prompt = f"""
## Leak Correlation Analysis

**Class under investigation**: `{class_name}`
**File**: `{relative_path}`
**Runtime evidence**: {context or "High instance count in heap histogram"}

Analyze this source code to find the root cause of the memory leak.

{LEAK_PATTERNS_CONTEXT}

---

## Source Code

```java
{content}
```

---

**Provide**:
1. The specific code pattern causing the leak
2. Line numbers (approximate)
3. Why instances of this class are not being garbage collected
4. Concrete fix with code example
"""

        return [TextContent(type="text", text=analysis_prompt)]

    return [TextContent(type="text", text=f"Unknown tool: {name}")]


# ── entry point ───────────────────────────────────────────────────────────────

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream,
                      app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
