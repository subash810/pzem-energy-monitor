<?php
/**
 * PZEM-004T readings page with history and aggregation, backed by MariaDB.
 * Shows meter 1 (before the stabiliser, the mains) only; pzemWithGraph.php shows both meters.
 * Copy of pzem.php plus two extra views; pzem.php itself is unchanged.
 *
 * Flow:  pzem_read.py -> myapp.pzem_readings -> this page.
 *
 *   GET pzemWithAggr.php                      -> the UI (Live / History / Aggregation buttons)
 *   GET pzemWithAggr.php?json=1&after=ID      -> every row newer than ID (oldest first, at most
 *                                                $MAX_POINTS) plus the newest row; Live view polls this
 *   GET pzemWithAggr.php?history=1&page=N     -> 10 rows per page, newest first
 *   GET pzemWithAggr.php?agg=1&range=R        -> MIN / MAX / AVG of the 7 values,
 *                                                R = all | 1h | 24h | 7d
 *
 * DB credentials come from /etc/pzem_db.ini ([db] host/user/password/database), the
 * same file pzem_read.py uses, so nothing secret lives in the web root.
 * If the table is still empty the Live view shows demo values so the layout can be reviewed.
 */
declare(strict_types=1);

$INI_FILE    = '/etc/pzem_db.ini';
$STALE_AFTER = 180;    // seconds without a new row before the page shows "Stale" (poller writes every 60 s)
$POLL_MS     = 600000; // how often the Live view asks for new readings (10 min)
$MAX_POINTS  = 60;     // readings kept in the power trend line; also the most rows one fetch returns
$PER_PAGE    = 10;     // rows per page in the History view

/** Allowed aggregation ranges: key => [label, SQL condition]. Whitelisted, never built from input. */
$AGG_RANGES = [
    'all' => ['All time',     '1 = 1'],
    '1h'  => ['Last hour',    'recorded_at >= NOW() - INTERVAL 1 HOUR'],
    '24h' => ['Last 24 hours', 'recorded_at >= NOW() - INTERVAL 24 HOUR'],
    '7d'  => ['Last 7 days',  'recorded_at >= NOW() - INTERVAL 7 DAY'],
];

/** Last database problem, as a plain sentence for the UI; '' when everything is fine. */
$DB_ERROR = '';

function db(string $ini): ?mysqli
{
    global $DB_ERROR;
    static $conn = null;
    if ($conn instanceof mysqli) {
        return $conn;
    }
    if (!is_readable($ini)) {
        $DB_ERROR = "Config file $ini is missing or not readable by the web server";
        return null;
    }
    $cfg = @parse_ini_file($ini, true);
    if (!is_array($cfg)) {
        $DB_ERROR = "Config file $ini is not valid INI syntax";
        return null;
    }
    if (!isset($cfg['db'])) {
        $DB_ERROR = "Config file $ini has no [db] section";
        return null;
    }
    $d = $cfg['db'];
    foreach (['user', 'password', 'database'] as $k) {
        if (empty($d[$k])) {
            $DB_ERROR = "Config file $ini [db] section is missing '$k'";
            return null;
        }
    }
    mysqli_report(MYSQLI_REPORT_OFF);
    $m = @new mysqli($d['host'] ?? 'localhost', $d['user'], $d['password'], $d['database']);
    if ($m->connect_error) {
        $DB_ERROR = match ($m->connect_errno) {
            1045 => "MariaDB refused the login for user '{$d['user']}' (wrong password in $ini?)",
            1049 => "MariaDB database '{$d['database']}' does not exist",
            2002, 2003 => "MariaDB is not running or not reachable at " . ($d['host'] ?? 'localhost'),
            default => 'MariaDB connect failed: ' . $m->connect_error,
        };
        return null;
    }
    $m->set_charset('utf8mb4');
    return $conn = $m;
}

/** Run a SELECT and return all rows, or null after setting $DB_ERROR. */
function query_all(string $ini, string $sql): ?array
{
    global $DB_ERROR;
    $m = db($ini);
    if ($m === null) {
        return null;
    }
    $res = $m->query($sql);
    if (!$res) {
        $DB_ERROR = $m->errno === 1146
            ? "Table pzem_readings does not exist in database, create it first"
            : 'Query failed: ' . $m->error;
        return null;
    }
    return $res->fetch_all(MYSQLI_ASSOC);
}

/** One DB row cast to the shape the UI expects. */
function shape_row(array $row): array
{
    return [
        'id'          => (int) $row['id'],
        'voltage'     => (float) $row['voltage'],
        'current'     => (float) $row['current'],
        'power'       => (float) $row['power'],
        'energy_wh'   => (int) $row['energy_wh'],
        'frequency'   => (float) $row['frequency'],
        'pf'          => (float) $row['pf'],
        'alarm'       => (bool) $row['alarm'],
        'ts'          => (int) $row['ts'],
        'recorded_at' => $row['recorded_at'],
    ];
}

const ROW_COLUMNS = 'id, voltage, current, power, energy_wh, frequency, pf, alarm, '
                  . 'UNIX_TIMESTAMP(recorded_at) AS ts, recorded_at';

/** Newest row from pzem_readings, or null. */
function read_latest(string $ini): ?array
{
    $rows = query_all($ini, 'SELECT ' . ROW_COLUMNS . ' FROM pzem_readings WHERE meter = 1 ORDER BY id DESC LIMIT 1');
    return $rows ? shape_row($rows[0]) : null; // empty table is not an error
}

/** Rows with id > $afterId, oldest first; if there are more than $limit, only the newest $limit. */
function read_since(string $ini, int $afterId, int $limit): ?array
{
    $rows = query_all($ini, sprintf(
        'SELECT * FROM (SELECT %s FROM pzem_readings WHERE meter = 1 AND id > %d ORDER BY id DESC LIMIT %d) t ORDER BY id',
        ROW_COLUMNS, $afterId, $limit
    ));
    return $rows === null ? null : array_map('shape_row', $rows);
}

/** One page of rows, newest first. */
function read_history(string $ini, int $page, int $perPage): ?array
{
    $count = query_all($ini, 'SELECT COUNT(*) AS n FROM pzem_readings WHERE meter = 1');
    if ($count === null) {
        return null;
    }
    $total = (int) $count[0]['n'];
    $pages = max(1, (int) ceil($total / $perPage));
    $page  = min(max(1, $page), $pages);
    $rows  = query_all($ini, sprintf(
        'SELECT %s FROM pzem_readings WHERE meter = 1 ORDER BY id DESC LIMIT %d OFFSET %d',
        ROW_COLUMNS, $perPage, ($page - 1) * $perPage
    ));
    if ($rows === null) {
        return null;
    }
    return [
        'rows'     => array_map('shape_row', $rows),
        'total'    => $total,
        'page'     => $page,
        'pages'    => $pages,
        'per_page' => $perPage,
    ];
}

/** MIN / MAX / AVG of the 7 values over one whitelisted range. */
function read_aggregates(string $ini, string $cond): ?array
{
    $fields = ['voltage', 'current', 'power', 'energy_wh', 'frequency', 'pf', 'alarm'];
    $sel = ['COUNT(*) AS n', 'UNIX_TIMESTAMP(MIN(recorded_at)) AS first_ts', 'UNIX_TIMESTAMP(MAX(recorded_at)) AS last_ts'];
    foreach ($fields as $f) {
        $sel[] = "MIN($f) AS min_$f";
        $sel[] = "MAX($f) AS max_$f";
        $sel[] = "AVG($f) AS avg_$f";
    }
    $rows = query_all($ini, 'SELECT ' . implode(', ', $sel) . " FROM pzem_readings WHERE meter = 1 AND ($cond)");
    if ($rows === null) {
        return null;
    }
    $r = $rows[0];
    $n = (int) $r['n'];
    $out = [
        'count'    => $n,
        'first_ts' => $n ? (int) $r['first_ts'] : null,
        'last_ts'  => $n ? (int) $r['last_ts'] : null,
        'min' => [], 'max' => [], 'avg' => [],
    ];
    foreach ($fields as $f) {
        foreach (['min', 'max', 'avg'] as $k) {
            $out[$k][$f] = $n ? (float) $r["{$k}_$f"] : null;
        }
    }
    return $out;
}

function send_json(array $payload): never
{
    header('Content-Type: application/json');
    header('Cache-Control: no-store');
    echo json_encode($payload);
    exit;
}

/* ---------- api: new readings as JSON ---------- */
if (isset($_GET['json'])) {
    $after = max(0, (int) filter_var($_GET['after'] ?? 0, FILTER_VALIDATE_INT));
    $rows  = read_since($INI_FILE, $after, $MAX_POINTS);
    // no new rows: still send the newest one so the page can tell how old it is
    $d = $rows ? end($rows) : ($rows === null ? null : read_latest($INI_FILE));
    send_json([
        'ok'          => $d !== null,
        'data'        => $d,
        'rows'        => $rows ?? [],
        'db'          => $DB_ERROR === '',
        'error'       => $DB_ERROR,
        'server_time' => time(),
        'stale_after' => $STALE_AFTER,
    ]);
}

/* ---------- api: history page ---------- */
if (isset($_GET['history'])) {
    $page = filter_var($_GET['page'] ?? 1, FILTER_VALIDATE_INT) ?: 1;
    $h = read_history($INI_FILE, $page, $PER_PAGE);
    send_json(['ok' => $h !== null, 'error' => $DB_ERROR] + ($h ?? []));
}

/* ---------- api: aggregates ---------- */
if (isset($_GET['agg'])) {
    $range = (string) ($_GET['range'] ?? 'all');
    if (!isset($AGG_RANGES[$range])) {
        $range = 'all';
    }
    $a = read_aggregates($INI_FILE, $AGG_RANGES[$range][1]);
    send_json(['ok' => $a !== null, 'error' => $DB_ERROR, 'range' => $range,
               'range_label' => $AGG_RANGES[$range][0]] + ($a ?? []));
}

/* ---------- page ---------- */
$rows   = read_since($INI_FILE, 0, $MAX_POINTS) ?? []; // last hour of readings fills the trend at once
$latest = $rows ? end($rows) : null;
$db_ok  = $DB_ERROR === '';
$demo   = $latest === null;
if ($demo) {
    // Same shape as one line of pzem_read.py output: 230.4 V  0.482 A  104.3 W  12345 Wh  50.0 Hz  PF 0.94
    $latest = [
        'voltage' => 230.4, 'current' => 0.482, 'power' => 104.3,
        'energy_wh' => 12345, 'frequency' => 50.0, 'pf' => 0.94,
        'alarm' => false, 'ts' => time(),
    ];
}
$initial = json_encode([
    'ok' => !$demo, 'demo' => $demo, 'db' => $db_ok, 'error' => $DB_ERROR, 'data' => $latest, 'rows' => $rows,
    'server_time' => time(), 'stale_after' => $STALE_AFTER,
]);
$ranges_js = json_encode(array_map(fn ($r) => $r[0], $AGG_RANGES));
?>
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PZEM Energy Monitor</title>
<style>
  :root {
    color-scheme: light;
    --page: #f9f9f7;
    --surface: #fcfcfb;
    --ink: #0b0b0b;
    --ink-2: #52514e;
    --muted: #898781;
    --hairline: #e1e0d9;
    --ring: rgba(11,11,11,0.10);
    --accent: #2a78d6;
    --accent-soft: #cde2fb;
    --on-accent: #ffffff;
    --good: #0ca30c;
    --good-text: #006300;
    --warning: #fab219;
    --warning-text: #7a5200;
    --critical: #d03b3b;
    --critical-text: #a02020;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --page: #0d0d0d;
      --surface: #1a1a19;
      --ink: #f0efec;
      --ink-2: #c3c2b7;
      --muted: #898781;
      --hairline: #2c2c2a;
      --ring: rgba(255,255,255,0.10);
      --accent: #3987e5;
      --accent-soft: #184f95;
      --good-text: #0ca30c;
      --warning-text: #fab219;
      --critical-text: #e66767;
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --page: #0d0d0d; --surface: #1a1a19; --ink: #f0efec; --ink-2: #c3c2b7;
    --hairline: #2c2c2a; --ring: rgba(255,255,255,0.10);
    --accent: #3987e5; --accent-soft: #184f95;
    --good-text: #0ca30c; --warning-text: #fab219; --critical-text: #e66767;
  }

  * { box-sizing: border-box; }
  html, body { margin: 0; }
  body {
    background: var(--page);
    color: var(--ink);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    font-size: 15px;
    line-height: 1.4;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 1040px; margin: 0 auto; padding: 24px 16px 40px; }

  header { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 16px; margin-bottom: 16px; }
  h1 { font-size: 20px; font-weight: 600; margin: 0; letter-spacing: -0.01em; }
  h2 { font-size: 16px; font-weight: 600; margin: 0; }
  .sub { color: var(--ink-2); font-size: 13px; }
  .spacer { flex: 1; }

  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 13px; font-weight: 600;
    border: 1px solid var(--ring); background: var(--surface);
  }
  .badge .dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
  .badge.live { color: var(--good-text); }
  .badge.live .dot { animation: pulse 1.6s ease-in-out infinite; }
  .badge.stale { color: var(--warning-text); }
  .badge.alarm { color: var(--critical-text); }
  .badge.demo { color: var(--ink-2); }
  .badge.error { color: var(--critical-text); }

  .error-box {
    display: none;
    margin-bottom: 16px; padding: 12px 16px; border-radius: 10px;
    background: color-mix(in srgb, var(--critical) 12%, var(--surface));
    border: 1px solid color-mix(in srgb, var(--critical) 40%, transparent);
    color: var(--critical-text); font-size: 14px;
  }
  .error-box.show { display: block; }
  .error-box strong { font-weight: 600; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }

  /* ---- view switcher (Live / History / Aggregation) and range selector ---- */
  .seg {
    display: inline-flex; flex-wrap: wrap; gap: 4px; padding: 4px;
    background: var(--surface); border: 1px solid var(--ring); border-radius: 10px;
  }
  .seg button {
    border: 0; background: transparent; color: var(--ink-2);
    font: inherit; font-size: 14px; font-weight: 500;
    padding: 6px 14px; border-radius: 7px; cursor: pointer;
  }
  .seg button:hover { color: var(--ink); background: color-mix(in srgb, var(--accent) 8%, transparent); }
  .seg button[aria-selected="true"] { background: var(--accent); color: var(--on-accent); }
  .seg button:focus-visible, .btn:focus-visible, .pg:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .seg.small button { font-size: 13px; padding: 5px 12px; }
  nav.views { margin-bottom: 16px; }

  .view[hidden] { display: none; }

  .btn {
    display: inline-flex; align-items: center; gap: 6px; height: 32px; padding: 0 12px;
    border: 1px solid var(--ring); border-radius: 8px; background: var(--surface); color: var(--ink);
    font: inherit; font-size: 13px; font-weight: 500; cursor: pointer;
  }
  .btn:hover { border-color: var(--accent); }

  .card {
    background: var(--surface);
    border: 1px solid var(--ring);
    border-radius: 14px;
    padding: 18px 20px;
  }

  .hero { display: grid; grid-template-columns: 1fr; gap: 16px; margin-bottom: 16px; }
  @media (min-width: 720px) { .hero { grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr); } }
  .hero .label { color: var(--ink-2); font-size: 13px; font-weight: 500; }
  .hero .value { font-size: 56px; font-weight: 600; line-height: 1.05; letter-spacing: -0.02em; margin-top: 6px; }
  .hero .unit { font-size: 22px; font-weight: 500; color: var(--ink-2); margin-left: 6px; }
  .hero .hint { color: var(--muted); font-size: 13px; margin-top: 10px; }

  .trend { display: flex; flex-direction: column; }
  .trend .label { display: flex; justify-content: space-between; align-items: baseline; }
  .trend .label span:last-child { color: var(--muted); font-size: 12px; }
  .trend svg { width: 100%; height: 96px; margin-top: 8px; display: block; overflow: visible; }
  .trend .range { display: flex; justify-content: space-between; color: var(--muted); font-size: 12px; margin-top: 6px; }

  .grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  @media (min-width: 600px) { .grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  @media (min-width: 900px) { .grid { grid-template-columns: repeat(5, minmax(0, 1fr)); } }
  .tile .label { color: var(--ink-2); font-size: 13px; font-weight: 500; }
  .tile .value { font-size: 28px; font-weight: 600; line-height: 1.1; margin-top: 6px; letter-spacing: -0.01em; }
  .tile .unit { font-size: 14px; font-weight: 500; color: var(--ink-2); margin-left: 4px; }
  .tile .hint { color: var(--muted); font-size: 12px; margin-top: 6px; min-height: 1.2em; }

  .meter { height: 6px; border-radius: 3px; background: var(--accent-soft); margin-top: 10px; overflow: hidden; }
  .meter > i { display: block; height: 100%; width: 0; background: var(--accent); border-radius: 3px; transition: width .4s ease; }

  /* ---- history table ---- */
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin-bottom: 12px; }
  .table-wrap { overflow-x: auto; margin: 0 -20px; padding: 0 20px; }
  table { width: 100%; border-collapse: collapse; font-size: 14px; font-variant-numeric: tabular-nums; }
  th {
    text-align: left; font-size: 12px; font-weight: 600; color: var(--ink-2);
    padding: 8px 10px; border-bottom: 1px solid var(--hairline); white-space: nowrap;
  }
  td { padding: 9px 10px; border-bottom: 1px solid var(--hairline); white-space: nowrap; }
  th.num, td.num { text-align: right; }
  tbody tr:hover { background: color-mix(in srgb, var(--accent) 6%, transparent); }
  td.muted { color: var(--muted); }
  td.alarm-yes { color: var(--critical-text); font-weight: 600; }
  .empty { color: var(--muted); text-align: center; padding: 28px 10px; }

  .pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-top: 14px; }
  .pager .pages { display: flex; flex-wrap: wrap; gap: 6px; }
  .pg {
    min-width: 34px; height: 32px; padding: 0 10px;
    border: 1px solid var(--ring); border-radius: 8px; background: var(--surface); color: var(--ink);
    font: inherit; font-size: 13px; font-variant-numeric: tabular-nums; cursor: pointer;
  }
  .pg:hover:not(:disabled) { border-color: var(--accent); }
  .pg[aria-current="page"] { background: var(--accent); color: var(--on-accent); border-color: transparent; }
  .pg:disabled { opacity: 0.4; cursor: default; }
  .pg.gap { border: 0; background: transparent; cursor: default; min-width: 20px; padding: 0; }

  /* ---- aggregation ---- */
  .agg-summary { color: var(--ink-2); font-size: 13px; margin: 12px 0 4px; }
  .agg-group { margin-top: 20px; }
  .agg-head { display: flex; align-items: baseline; gap: 10px; margin-bottom: 10px; }
  .agg-head .sub { font-size: 12px; }
  .agg-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  @media (min-width: 600px) { .agg-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
  @media (min-width: 1000px) { .agg-grid { grid-template-columns: repeat(7, minmax(0, 1fr)); } }
  .agg-grid .card { padding: 14px 14px; }
  .agg-grid .tile .value { font-size: 22px; }
  .agg-grid .tile .unit { font-size: 13px; }

  footer { margin-top: 20px; color: var(--muted); font-size: 12px; display: flex; flex-wrap: wrap; gap: 6px 16px; }
  footer code { font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: var(--ink-2); }

  .updating .value { transition: opacity .15s; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>PZEM Energy Monitor</h1>
      <div class="sub">PZEM-004T v3 · readings from MariaDB</div>
    </div>
    <div class="spacer"></div>
    <span class="badge live" id="status"><span class="dot"></span><span id="statusText">Live</span></span>
    <span class="sub" id="updated">Updated just now</span>
  </header>

  <nav class="views">
    <div class="seg" role="tablist" aria-label="View">
      <button type="button" role="tab" data-view="live" aria-selected="true">Live</button>
      <button type="button" role="tab" data-view="history" aria-selected="false">History</button>
      <button type="button" role="tab" data-view="aggregation" aria-selected="false">Aggregation</button>
    </div>
  </nav>

  <div class="error-box" id="errorBox" role="alert"><strong>Database error:</strong> <span id="errorText"></span></div>

  <!-- ============================== LIVE ============================== -->
  <div class="view" id="view-live">
    <section class="hero">
      <div class="card">
        <div class="label">Active power</div>
        <div class="value"><span id="power">0.0</span><span class="unit">W</span></div>
        <div class="hint" id="powerHint">Apparent 0.0 VA</div>
      </div>
      <div class="card trend">
        <div class="label"><span>Power, recent readings (<span id="trendCount">0</span>)</span><span>W</span></div>
        <svg id="spark" viewBox="0 0 300 96" preserveAspectRatio="none" aria-hidden="true">
          <line x1="0" y1="95" x2="300" y2="95" stroke="var(--hairline)" stroke-width="1" vector-effect="non-scaling-stroke"/>
          <polyline id="sparkLine" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" points=""/>
          <circle id="sparkDot" r="4" fill="var(--accent)" stroke="var(--surface)" stroke-width="2" vector-effect="non-scaling-stroke" cx="-10" cy="-10"/>
        </svg>
        <div class="range"><span id="sparkMin">min –</span><span id="sparkMax">max –</span></div>
      </div>
    </section>

    <section class="grid">
      <div class="card tile">
        <div class="label">Voltage</div>
        <div class="value"><span id="voltage">0.0</span><span class="unit">V</span></div>
        <div class="hint" id="voltageHint"></div>
      </div>
      <div class="card tile">
        <div class="label">Current</div>
        <div class="value"><span id="current">0.000</span><span class="unit">A</span></div>
        <div class="hint" id="currentHint"></div>
      </div>
      <div class="card tile">
        <div class="label">Energy</div>
        <div class="value"><span id="energy">0</span><span class="unit" id="energyUnit">Wh</span></div>
        <div class="hint" id="energyHint"></div>
      </div>
      <div class="card tile">
        <div class="label">Frequency</div>
        <div class="value"><span id="frequency">0.0</span><span class="unit">Hz</span></div>
        <div class="hint" id="frequencyHint"></div>
      </div>
      <div class="card tile">
        <div class="label">Power factor</div>
        <div class="value"><span id="pf">0.00</span></div>
        <div class="meter"><i id="pfBar"></i></div>
      </div>
    </section>

    <footer>
      <span>Reading recorded <span id="receivedAt">–</span> <span id="rowId"></span></span>
      <span>Refresh every <?= $POLL_MS >= 60000 ? round($POLL_MS / 60000) . ' min' : (int) ($POLL_MS / 1000) . ' s' ?></span>
      <span id="sourceNote"></span>
    </footer>
  </div>

  <!-- ============================= HISTORY ============================ -->
  <div class="view" id="view-history" hidden>
    <section class="card">
      <div class="toolbar">
        <h2>Reading history</h2>
        <span class="sub" id="histInfo">–</span>
        <div class="spacer"></div>
        <button type="button" class="btn" id="histRefresh">Refresh</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th class="num">#</th>
              <th>Recorded at</th>
              <th class="num">Voltage (V)</th>
              <th class="num">Current (A)</th>
              <th class="num">Power (W)</th>
              <th class="num">Energy (Wh)</th>
              <th class="num">Frequency (Hz)</th>
              <th class="num">PF</th>
              <th>Alarm</th>
            </tr>
          </thead>
          <tbody id="histBody">
            <tr><td colspan="9" class="empty">Loading…</td></tr>
          </tbody>
        </table>
      </div>
      <div class="pager">
        <span class="sub" id="histPageInfo"></span>
        <div class="pages" id="histPages"></div>
      </div>
    </section>
  </div>

  <!-- =========================== AGGREGATION ========================== -->
  <div class="view" id="view-aggregation" hidden>
    <div class="toolbar">
      <div class="seg small" role="tablist" aria-label="Period" id="aggRanges"></div>
      <div class="spacer"></div>
      <button type="button" class="btn" id="aggRefresh">Refresh</button>
    </div>
    <div class="agg-summary" id="aggSummary">–</div>
    <div id="aggGroups"></div>
  </div>
</div>

<script>
(function () {
  const INITIAL = <?= $initial ?>;
  const POLL_MS = <?= (int) $POLL_MS ?>;
  const RANGES  = <?= $ranges_js ?>;
  const MAX_POINTS = <?= (int) $MAX_POINTS ?>;

  const $ = (id) => document.getElementById(id);
  const fmt = (n, d) => Number(n).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
  const when = (ts) => new Date(ts * 1000).toLocaleString();

  const history = [];   // recent power values for the sparkline
  let lastId = 0;       // id of the newest row in the sparkline; sent as ?after= so only new rows come back
  let lastTs = null;    // ts of the newest reading on screen
  let serverOffset = 0; // server_time - Date.now()/1000

  function showError(msg) {
    const box = $('errorBox');
    if (msg) { $('errorText').textContent = msg; box.classList.add('show'); }
    else { box.classList.remove('show'); }
  }

  /** Fetch one of this page's JSON endpoints; shows any failure in the error box and returns null. */
  async function getJSON(query) {
    const url = location.pathname + '?' + query;
    try {
      const r = await fetch(url, { cache: 'no-store' });
      if (!r.ok) {
        showError('Server returned HTTP ' + r.status + ' for ' + url + ' (check Apache error log)');
        return null;
      }
      return await r.json();
    } catch (err) {
      showError('Cannot reach the server: ' + err.message);
      return null;
    }
  }

  /** Energy counter as [value text, unit], switching to kWh at 1000 Wh like the live tile. */
  function energyParts(e) {
    return e >= 1000 ? [fmt(e / 1000, e >= 100000 ? 1 : 2), 'kWh'] : [fmt(e, e % 1 ? 1 : 0), 'Wh'];
  }

  /* ============================ LIVE ============================ */
  function render(payload) {
    const d = payload.data;
    if (!d) return;
    serverOffset = payload.server_time - Date.now() / 1000;

    const v = +d.voltage, i = +d.current, p = +d.power, e = +d.energy_wh, f = +d.frequency, pf = +d.pf;

    $('power').textContent = fmt(p, 1);
    $('powerHint').textContent = 'Apparent ' + fmt(v * i, 1) + ' VA';

    $('voltage').textContent = fmt(v, 1);
    $('voltageHint').textContent = (v < 200 || v > 250) ? 'Outside 200–250 V' : 'Nominal';

    $('current').textContent = fmt(i, 3);
    $('currentHint').textContent = fmt(i * 1000, 0) + ' mA';

    const [ev, eu] = energyParts(e);
    $('energy').textContent = ev;
    $('energyUnit').textContent = eu;
    $('energyHint').textContent = e >= 1000 ? fmt(e, 0) + ' Wh total' : 'Total since reset';

    $('frequency').textContent = fmt(f, 1);
    $('frequencyHint').textContent = Math.abs(f - 50) <= 0.5 ? '50 Hz grid' : Math.abs(f - 60) <= 0.5 ? '60 Hz grid' : 'Off nominal';

    $('pf').textContent = fmt(pf, 2);
    $('pfBar').style.width = Math.max(0, Math.min(1, pf)) * 100 + '%';

    // sparkline: one point per row not drawn yet (one fetch brings every row since the last)
    const fresh = (payload.rows || []).filter((r) => r.id > lastId);
    for (const r of fresh) history.push(+r.power);
    if (fresh.length) lastId = fresh[fresh.length - 1].id;
    else if (payload.demo && !history.length) history.push(p);
    history.splice(0, Math.max(0, history.length - MAX_POINTS));
    drawSpark();
    lastTs = d.ts;

    // status + timestamps
    const age = Math.max(0, Math.round(payload.server_time - d.ts));
    const status = $('status'), text = $('statusText');
    status.className = 'badge';
    showError(payload.error);
    if (payload.error) {
      status.classList.add('error'); text.textContent = 'DB error';
      $('sourceNote').textContent = payload.demo ? 'Showing sample values' : 'Showing last reading received before the error';
    } else if (payload.demo) {
      status.classList.add('demo'); text.textContent = 'Demo data';
      $('sourceNote').textContent = 'No rows in pzem_readings yet, showing sample values';
    } else if (d.alarm) {
      status.classList.add('alarm'); text.textContent = 'Alarm';
      $('sourceNote').textContent = 'Power threshold alarm reported by the meter';
    } else if (age > payload.stale_after) {
      status.classList.add('stale'); text.textContent = 'Stale';
      $('sourceNote').textContent = 'No new row for ' + age + ' s, is pzem_read.py running?';
    } else {
      status.classList.add('live'); text.textContent = 'Live';
      $('sourceNote').textContent = '';
    }
    $('receivedAt').textContent = when(d.ts);
    $('rowId').textContent = d.id ? '(row #' + d.id + ')' : '';
    tickAge();
  }

  function tickAge() {
    if (lastTs === null) return;
    const age = Math.max(0, Math.round(Date.now() / 1000 + serverOffset - lastTs));
    $('updated').textContent = age < 2 ? 'Updated just now' : 'Updated ' + age + ' s ago';
  }

  function drawSpark() {
    const W = 300, H = 96, pad = 6;
    const n = history.length;
    $('trendCount').textContent = n;
    if (n === 0) return;
    const min = Math.min(...history), max = Math.max(...history);
    const span = (max - min) || 1;
    const x = (k) => n === 1 ? W / 2 : (k / (n - 1)) * W;
    const y = (val) => H - pad - ((val - min) / span) * (H - 2 * pad);
    const pts = history.map((val, k) => x(k).toFixed(1) + ',' + y(val).toFixed(1));
    $('sparkLine').setAttribute('points', pts.join(' '));
    const dot = $('sparkDot');
    dot.setAttribute('cx', x(n - 1)); dot.setAttribute('cy', y(history[n - 1]));
    $('sparkMin').textContent = 'min ' + fmt(min, 1);
    $('sparkMax').textContent = 'max ' + fmt(max, 1);
  }

  async function poll() {
    const payload = await getJSON('json=1&after=' + lastId);
    if (!payload) return; // getJSON already showed why; keep the last values on screen
    if (payload.ok) {
      payload.demo = false;
      render(payload);
    } else {
      // no row yet, or a DB error: show the reason without clearing the numbers on screen
      showError(payload.error || '');
      if (payload.error) {
        $('status').className = 'badge error';
        $('statusText').textContent = 'DB error';
      }
    }
  }

  /* =========================== HISTORY ========================== */
  let histPage = 1;

  function cell(text, cls) {
    const td = document.createElement('td');
    td.textContent = text;
    if (cls) td.className = cls;
    return td;
  }

  function pageButton(label, page, opts = {}) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'pg' + (opts.gap ? ' gap' : '');
    b.textContent = label;
    if (opts.aria) b.setAttribute('aria-label', opts.aria);
    if (opts.current) b.setAttribute('aria-current', 'page');
    if (opts.disabled || opts.gap) b.disabled = true;
    else b.addEventListener('click', () => loadHistory(page));
    return b;
  }

  async function loadHistory(page) {
    const res = await getJSON('history=1&page=' + encodeURIComponent(page));
    if (!res) return;
    if (!res.ok) { showError(res.error || 'Could not load history'); return; }
    showError('');
    histPage = res.page;

    const body = $('histBody');
    body.replaceChildren();
    if (!res.rows.length) {
      const tr = document.createElement('tr');
      const td = cell('No readings stored yet', 'empty');
      td.colSpan = 9;
      tr.appendChild(td);
      body.appendChild(tr);
    }
    for (const r of res.rows) {
      const tr = document.createElement('tr');
      tr.append(
        cell(r.id, 'num muted'),
        cell(when(r.ts)),
        cell(fmt(r.voltage, 1), 'num'),
        cell(fmt(r.current, 3), 'num'),
        cell(fmt(r.power, 1), 'num'),
        cell(fmt(r.energy_wh, 0), 'num'),
        cell(fmt(r.frequency, 1), 'num'),
        cell(fmt(r.pf, 2), 'num'),
        r.alarm ? cell('Yes', 'alarm-yes') : cell('No', 'muted'),
      );
      body.appendChild(tr);
    }

    const from = res.total ? (res.page - 1) * res.per_page + 1 : 0;
    const to = Math.min(res.page * res.per_page, res.total);
    $('histInfo').textContent = res.total ? fmt(res.total, 0) + ' readings, newest first' : 'No readings';
    $('histPageInfo').textContent = res.total
      ? 'Showing ' + fmt(from, 0) + '–' + fmt(to, 0) + ' of ' + fmt(res.total, 0) + ' · page ' + res.page + ' of ' + res.pages
      : '';

    // pager: First, Prev, a window of page numbers with gaps, Next, Last
    const pages = $('histPages');
    pages.replaceChildren();
    const p = res.page, n = res.pages;
    pages.append(
      pageButton('«', 1, { disabled: p === 1, aria: 'First page' }),
      pageButton('‹', p - 1, { disabled: p === 1, aria: 'Previous page' }),
    );
    const lo = Math.max(1, p - 2), hi = Math.min(n, p + 2);
    if (lo > 1) pages.append(pageButton('1', 1));
    if (lo > 2) pages.append(pageButton('…', 0, { gap: true }));
    for (let k = lo; k <= hi; k++) pages.append(pageButton(String(k), k, { current: k === p }));
    if (hi < n - 1) pages.append(pageButton('…', 0, { gap: true }));
    if (hi < n) pages.append(pageButton(String(n), n));
    pages.append(
      pageButton('›', p + 1, { disabled: p === n, aria: 'Next page' }),
      pageButton('»', n, { disabled: p === n, aria: 'Last page' }),
    );
  }

  /* ========================= AGGREGATION ======================== */
  const METRICS = [
    { key: 'voltage',   label: 'Voltage',      unit: 'V',  d: 1 },
    { key: 'current',   label: 'Current',      unit: 'A',  d: 3 },
    { key: 'power',     label: 'Power',        unit: 'W',  d: 1 },
    { key: 'energy_wh', label: 'Energy',       unit: 'Wh', d: 0 },
    { key: 'frequency', label: 'Frequency',    unit: 'Hz', d: 1 },
    { key: 'pf',        label: 'Power factor', unit: '',   d: 2 },
    { key: 'alarm',     label: 'Alarm',        unit: '',   d: 0 },
  ];
  const GROUPS = [
    { key: 'min', title: 'Minimum', note: 'lowest value recorded in the period' },
    { key: 'max', title: 'Maximum', note: 'highest value recorded in the period' },
    { key: 'avg', title: 'Average', note: 'mean of all readings in the period' },
  ];
  let aggRange = 'all';

  function aggTile(metric, group, value, res) {
    let text, unit = metric.unit, hint = '';
    if (value === null) {
      text = '–';
    } else if (metric.key === 'energy_wh') {
      [text, unit] = energyParts(value);
      if (group === 'min') hint = 'Counter at start';
      if (group === 'max') hint = 'Counter at end';
      if (group === 'avg') {
        const used = res.max.energy_wh - res.min.energy_wh;
        hint = 'Used in period ' + energyParts(used).join(' ');
      }
    } else if (metric.key === 'alarm') {
      if (group === 'avg') { text = fmt(value * 100, 1); unit = '%'; hint = 'of readings in alarm'; }
      else { text = value ? 'Yes' : 'No'; hint = group === 'max' ? (value ? 'Alarm seen' : 'Never in alarm') : ''; }
    } else if (metric.key === 'current') {
      text = fmt(value, 3); hint = fmt(value * 1000, 0) + ' mA';
    } else {
      // averages get one extra decimal so small changes stay visible
      text = fmt(value, metric.d + (group === 'avg' ? 1 : 0));
    }

    const card = document.createElement('div');
    card.className = 'card tile';
    const label = document.createElement('div'); label.className = 'label'; label.textContent = metric.label;
    const val = document.createElement('div'); val.className = 'value';
    const num = document.createElement('span'); num.textContent = text;
    val.appendChild(num);
    if (unit && value !== null) { const u = document.createElement('span'); u.className = 'unit'; u.textContent = unit; val.appendChild(u); }
    const h = document.createElement('div'); h.className = 'hint'; h.textContent = hint;
    card.append(label, val, h);
    if (metric.key === 'pf' && value !== null) {
      const m = document.createElement('div'); m.className = 'meter';
      const bar = document.createElement('i'); bar.style.width = Math.max(0, Math.min(1, value)) * 100 + '%';
      m.appendChild(bar); card.appendChild(m);
    }
    return card;
  }

  function buildRangeButtons() {
    const box = $('aggRanges');
    for (const [key, label] of Object.entries(RANGES)) {
      const b = document.createElement('button');
      b.type = 'button'; b.setAttribute('role', 'tab'); b.dataset.range = key; b.textContent = label;
      b.setAttribute('aria-selected', String(key === aggRange));
      b.addEventListener('click', () => { aggRange = key; loadAgg(); });
      box.appendChild(b);
    }
  }

  async function loadAgg() {
    for (const b of $('aggRanges').children) b.setAttribute('aria-selected', String(b.dataset.range === aggRange));
    const res = await getJSON('agg=1&range=' + encodeURIComponent(aggRange));
    if (!res) return;
    if (!res.ok) { showError(res.error || 'Could not load aggregates'); return; }
    showError('');

    $('aggSummary').textContent = res.count
      ? fmt(res.count, 0) + ' readings, ' + res.range_label.toLowerCase() + ', from ' + when(res.first_ts) + ' to ' + when(res.last_ts)
      : 'No readings in ' + res.range_label.toLowerCase() + '.';

    const groups = $('aggGroups');
    groups.replaceChildren();
    if (!res.count) return;
    for (const g of GROUPS) {
      const sec = document.createElement('section');
      sec.className = 'agg-group';
      const head = document.createElement('div'); head.className = 'agg-head';
      const h2 = document.createElement('h2'); h2.textContent = g.title;
      const note = document.createElement('span'); note.className = 'sub'; note.textContent = g.note;
      head.append(h2, note);
      const grid = document.createElement('div'); grid.className = 'agg-grid';
      for (const m of METRICS) grid.appendChild(aggTile(m, g.key, res[g.key][m.key], res));
      sec.append(head, grid);
      groups.appendChild(sec);
    }
  }

  /* ============================ VIEWS =========================== */
  const VIEWS = ['live', 'history', 'aggregation'];

  function setView(v, push = true) {
    if (!VIEWS.includes(v)) v = 'live';
    for (const name of VIEWS) $('view-' + name).hidden = name !== v;
    for (const b of document.querySelectorAll('nav.views [data-view]')) b.setAttribute('aria-selected', String(b.dataset.view === v));
    if (push) history_replace(v);
    if (v === 'history') loadHistory(histPage);
    if (v === 'aggregation') loadAgg();
  }
  // keep the chosen view in the URL (#history, #aggregation) so a reload stays on it
  function history_replace(v) { window.history.replaceState(null, '', v === 'live' ? location.pathname : '#' + v); }

  for (const b of document.querySelectorAll('nav.views [data-view]')) b.addEventListener('click', () => setView(b.dataset.view));
  $('histRefresh').addEventListener('click', () => loadHistory(histPage));
  $('aggRefresh').addEventListener('click', loadAgg);
  window.addEventListener('hashchange', () => setView(location.hash.slice(1), false));

  buildRangeButtons();
  render(INITIAL);
  setView(location.hash.slice(1) || 'live', false);
  setInterval(poll, POLL_MS);
  // History view: reload the rows on screen every POLL_MS (10 min), without any click
  setInterval(() => { if (!$('view-history').hidden) loadHistory(histPage); }, POLL_MS);
  setInterval(tickAge, 1000);
})();
</script>
</body>
</html>
