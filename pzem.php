<?php
/**
 * PZEM-004T live readings page, backed by MariaDB.
 * Shows meter 1 (before the stabiliser, the mains) only; pzemWithGraph.php shows both meters.
 *
 * Flow:  pzem_read.py -> myapp.pzem_readings -> this page shows the newest row.
 *
 *   GET pzem.php         -> the dashboard UI (server-renders the latest row, then polls)
 *   GET pzem.php?json=1  -> newest row as JSON (used by the page to refresh itself)
 *
 * DB credentials come from /etc/pzem_db.ini ([db] host/user/password/database), the
 * same file pzem_read.py uses, so nothing secret lives in the web root.
 * If the table is still empty the page shows demo values so the layout can be reviewed.
 */
declare(strict_types=1);

$INI_FILE    = '/etc/pzem_db.ini';
$STALE_AFTER = 180;   // seconds without a new row before the page shows "Stale" (poller writes every 1 s)
$POLL_MS     = 600000; // how often the browser asks for a fresh reading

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

/** Newest row from pzem_readings, in the shape the UI expects, or null. */
function read_latest(string $ini): ?array
{
    global $DB_ERROR;
    $m = db($ini);
    if ($m === null) {
        return null;
    }
    $res = $m->query(
        'SELECT id, voltage, current, power, energy_wh, frequency, pf, alarm, '
        . 'UNIX_TIMESTAMP(recorded_at) AS ts, recorded_at '
        . 'FROM pzem_readings WHERE meter = 1 ORDER BY id DESC LIMIT 1' // meter 1: before the stabiliser (mains)
    );
    if (!$res) {
        $DB_ERROR = $m->errno === 1146
            ? "Table pzem_readings does not exist in database, create it first"
            : 'Query failed: ' . $m->error;
        return null;
    }
    if (!($row = $res->fetch_assoc())) {
        return null; // table exists but is empty: not an error
    }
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

/* ---------- api: latest reading as JSON ---------- */
if (isset($_GET['json'])) {
    header('Content-Type: application/json');
    header('Cache-Control: no-store');
    $d = read_latest($INI_FILE);
    echo json_encode([
        'ok'          => $d !== null,
        'data'        => $d,
        'db'          => $DB_ERROR === '',
        'error'       => $DB_ERROR,
        'server_time' => time(),
        'stale_after' => $STALE_AFTER,
    ]);
    exit;
}

/* ---------- page ---------- */
$latest = read_latest($INI_FILE);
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
    'ok' => !$demo, 'demo' => $demo, 'db' => $db_ok, 'error' => $DB_ERROR, 'data' => $latest,
    'server_time' => time(), 'stale_after' => $STALE_AFTER,
]);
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

  header { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 16px; margin-bottom: 20px; }
  h1 { font-size: 20px; font-weight: 600; margin: 0; letter-spacing: -0.01em; }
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
      <div class="sub">PZEM-004T v3 · latest reading from MariaDB</div>
    </div>
    <div class="spacer"></div>
    <span class="badge live" id="status"><span class="dot"></span><span id="statusText">Live</span></span>
    <span class="sub" id="updated">Updated just now</span>
  </header>

  <div class="error-box" id="errorBox" role="alert"><strong>Database error:</strong> <span id="errorText"></span></div>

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
    <span>Refresh every <?= (int) ($POLL_MS / 1000) ?> s</span>
    <span id="sourceNote"></span>
  </footer>
</div>

<script>
(function () {
  const INITIAL = <?= $initial ?>;
  const POLL_MS = <?= (int) $POLL_MS ?>;
  const MAX_POINTS = 60;

  const $ = (id) => document.getElementById(id);
  const fmt = (n, d) => Number(n).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });

  const history = [];   // recent power values for the sparkline
  let lastTs = null;    // ts of the last reading we drew
  let serverOffset = 0; // server_time - Date.now()/1000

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

    if (e >= 1000) {
      $('energy').textContent = fmt(e / 1000, e >= 100000 ? 1 : 2);
      $('energyUnit').textContent = 'kWh';
      $('energyHint').textContent = fmt(e, 0) + ' Wh total';
    } else {
      $('energy').textContent = fmt(e, 0);
      $('energyUnit').textContent = 'Wh';
      $('energyHint').textContent = 'Total since reset';
    }

    $('frequency').textContent = fmt(f, 1);
    $('frequencyHint').textContent = Math.abs(f - 50) <= 0.5 ? '50 Hz grid' : Math.abs(f - 60) <= 0.5 ? '60 Hz grid' : 'Off nominal';

    $('pf').textContent = fmt(pf, 2);
    $('pfBar').style.width = Math.max(0, Math.min(1, pf)) * 100 + '%';

    // sparkline: only add a point when a new row arrived
    if (d.ts !== lastTs) {
      lastTs = d.ts;
      history.push(p);
      if (history.length > MAX_POINTS) history.shift();
      drawSpark();
    }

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
    $('receivedAt').textContent = new Date(d.ts * 1000).toLocaleString();
    $('rowId').textContent = d.id ? '(row #' + d.id + ')' : '';
    tickAge();
  }

  function showError(msg) {
    const box = $('errorBox');
    if (msg) { $('errorText').textContent = msg; box.classList.add('show'); }
    else { box.classList.remove('show'); }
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
    let payload;
    try {
      const r = await fetch(location.pathname + '?json=1', { cache: 'no-store' });
      if (!r.ok) {
        showError('Server returned HTTP ' + r.status + ' for ' + location.pathname + '?json=1 (check Apache error log)');
        return;
      }
      payload = await r.json();
    } catch (err) {
      // fetch failed or reply was not JSON: say so, keep the last values on screen
      showError('Cannot reach the server: ' + err.message);
      return;
    }
    if (payload.ok) {
      payload.demo = false;
      render(payload);
    } else {
      // no row yet, or a DB error: show the reason without clearing the numbers on screen
      showError(payload.error || '');
      if (payload.error) {
        const status = $('status');
        status.className = 'badge error';
        $('statusText').textContent = 'DB error';
      }
    }
  }

  render(INITIAL);
  setInterval(poll, POLL_MS);
  setInterval(tickAge, 1000);
})();
</script>
</body>
</html>
