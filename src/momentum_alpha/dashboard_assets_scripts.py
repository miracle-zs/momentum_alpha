from __future__ import annotations

from functools import lru_cache

from .dashboard_assets_scripts_core_live import render_dashboard_core_live_script

@lru_cache(maxsize=1)
def render_dashboard_scripts() -> str:
    return """  <script>
    const ACCOUNT_METRIC_STORAGE_KEY = 'dashboard.account.metric';
    const ACCOUNT_RANGE_STORAGE_KEY = 'dashboard.account.range';
    const COLLAPSED_SECTIONS_STORAGE_KEY = 'dashboard.collapsed-sections';

    function getAccountMetricsData() {{
      const jsonNode = document.getElementById('account-metrics-json');
      if (!jsonNode) return [];
      try {{
        return JSON.parse(jsonNode.textContent || '[]');
      }} catch (error) {{
        console.error(error);
        return [];
      }}
    }}
""" + render_dashboard_core_live_script() + """
    function getCollapsedSections() {{
      try {{
        return JSON.parse(localStorage.getItem(COLLAPSED_SECTIONS_STORAGE_KEY) || '[]');
      }} catch (error) {{
        return [];
      }}
    }}
    function writeCollapsedSections(nextCollapsedSections) {{
      localStorage.setItem(COLLAPSED_SECTIONS_STORAGE_KEY, JSON.stringify(nextCollapsedSections));
    }}
    function applyCollapsedSections() {{
      const collapsedSections = new Set(getCollapsedSections());
      document.querySelectorAll('[data-collapsible-section]').forEach((section) => {{
        const sectionKey = section.dataset.collapsibleSection;
        const isCollapsed = collapsedSections.has(sectionKey);
        section.classList.toggle('is-collapsed', isCollapsed);
        const toggle = section.querySelector('[data-section-toggle]');
        if (toggle) toggle.textContent = isCollapsed ? 'Expand' : 'Collapse';
      }});
    }}
    function formatAccountValue(value, signed = false, suffix = '') {{
      if (value === null || value === undefined || Number.isNaN(value)) return 'n/a';
      const numericValue = Number(value);
      if (signed && numericValue === 0) return `0.00${{suffix}}`;
      const formatted = numericValue.toLocaleString(undefined, {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
      const withSign = signed ? `${{numericValue > 0 ? '+' : ''}}${{formatted}}` : formatted;
      return `${{withSign}}${{suffix}}`;
    }}
    function formatAccountWindowTimestamp(timestamp) {{
      if (!timestamp) return 'n/a';
      const date = new Date(timestamp);
      const parts = new Intl.DateTimeFormat('zh-CN', {{
        hour12: false,
        timeZone: 'Asia/Shanghai',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit'
      }}).formatToParts(date);
      const lookup = Object.fromEntries(parts.map((part) => [part.type, part.value]));
      return `${{lookup.month}}-${{lookup.day}} ${{lookup.hour}}:${{lookup.minute}}`;
    }}
    function buildAccountChartSvg(points, metric) {{
      if (!points.length) {{
        return `<div class="chart-empty"><span class="chart-empty-icon">◎</span><span>waiting for account history</span></div>`;
      }}
      const width = 920;
      const height = 280;
      const padX = 56;
      const padY = 20;
      const values = points.map((point) => point[metric]);
      const numericValues = values.filter((value) => value !== null && value !== undefined && !Number.isNaN(value));
      if (!numericValues.length || numericValues.length !== values.length) {{
        return `<div class="chart-empty"><span class="chart-empty-icon">◎</span><span>waiting for visible metric data</span></div>`;
      }}
      let minValue = Math.min(...numericValues);
      let maxValue = Math.max(...numericValues);
      if (maxValue === minValue) {{
        if (maxValue >= 0) {{
          minValue = 0;
          maxValue = Math.max(maxValue * 1.2, maxValue === 0 ? 1 : maxValue * 1.2);
        }} else {{
          minValue = Math.min(maxValue * 1.2, -1);
          maxValue = 0;
        }}
      }}
      const spread = Math.max(maxValue - minValue, 1e-9);
      const chartWidth = width - padX * 2;
      const chartHeight = height - padY * 2;
      const axisSuffix = metric.endsWith('_pct') ? '%' : '';
      function formatAccountAxisValue(value) {{
        const magnitude = Math.max(Math.abs(minValue), Math.abs(maxValue), spread);
        if (magnitude >= 100) return value.toLocaleString(undefined, {{ minimumFractionDigits: 0, maximumFractionDigits: 0 }});
        if (magnitude >= 10) return value.toLocaleString(undefined, {{ minimumFractionDigits: 1, maximumFractionDigits: 1 }});
        if (magnitude >= 1) return value.toLocaleString(undefined, {{ minimumFractionDigits: 1, maximumFractionDigits: 1 }});
        if (magnitude >= 0.1) return value.toLocaleString(undefined, {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
        return value.toLocaleString(undefined, {{ minimumFractionDigits: 3, maximumFractionDigits: 3 }});
      }}
      const coords = numericValues.map((value, index) => {{
        const x = padX + (chartWidth * index / Math.max(values.length - 1, 1));
        const y = padY + chartHeight - (((value - minValue) / spread) * chartHeight);
        return [x, y];
      }});
      const polyline = coords.map(([x, y]) => `${{x.toFixed(2)}},${{y.toFixed(2)}}`).join(' ');
      const area = `${{coords[0][0].toFixed(2)}},${{(height - padY).toFixed(2)}} ` + polyline + ` ${{coords[coords.length - 1][0].toFixed(2)}},${{(height - padY).toFixed(2)}}`;
      const palette = {{ equity: '#4cc9f0', adjusted_equity: '#ffbc42', wallet_balance: '#36d98a', unrealized_pnl: '#a855f7', margin_usage_pct: '#ff8c42' }};
      const stroke = palette[metric] || '#4cc9f0';
      let grid = '';
      let labels = '';
      for (let i = 0; i < 5; i++) {{
        const y = padY + (chartHeight * i / 4);
        const val = maxValue - (spread * i / 4);
        grid += `<line x1="${{padX}}" y1="${{y.toFixed(2)}}" x2="${{width - padX}}" y2="${{y.toFixed(2)}}" class="account-grid-line" />`;
        labels += `<text x="${{padX - 8}}" y="${{(y + 4).toFixed(2)}}" class="account-axis-label" text-anchor="end">${{formatAccountAxisValue(val)}}${{axisSuffix}}</text>`;
      }}
      const last = coords[coords.length - 1];
      return `
        <svg viewBox="0 0 ${{width}} ${{height}}" class="account-chart-svg" role="img" aria-label="${{metric}} account chart">
          <defs>
            <linearGradient id="account-gradient-${{metric}}" x1="0%" y1="0%" x2="0%" y2="100%">
              <stop offset="0%" stop-color="${{stroke}}" stop-opacity="0.38"></stop>
              <stop offset="100%" stop-color="${{stroke}}" stop-opacity="0.02"></stop>
            </linearGradient>
          </defs>
          ${{grid}}
          ${{labels}}
          <polygon points="${{area}}" fill="url(#account-gradient-${{metric}})" class="account-series-area"></polygon>
          <polyline points="${{polyline}}" stroke="${{stroke}}" class="account-series-line"></polyline>
          <circle cx="${{last[0].toFixed(2)}}" cy="${{last[1].toFixed(2)}}" r="4" fill="${{stroke}}" class="account-last-dot"></circle>
        </svg>`;
    }}
    function updateAccountOverview(points, metric, range) {{
      if (!points.length) return;
      const first = points[0];
      const last = points[points.length - 1];
      const numericValues = points
        .map((point) => ({{
          equity: point.equity,
          wallet_balance: point.wallet_balance,
          adjusted_equity: point.adjusted_equity,
          unrealized_pnl: point.unrealized_pnl,
          margin_usage_pct: point.margin_usage_pct,
        }}));
      const equityPoints = numericValues
        .map((point) => point.equity)
        .filter((value) => value !== null && value !== undefined && !Number.isNaN(value));
      const peakEquity = equityPoints.length ? Math.max(...equityPoints) : null;
      const marginUsagePoints = points
        .map((point) => point.margin_usage_pct)
        .filter((value) => value !== null && value !== undefined && !Number.isNaN(value));
      const currentEquity = last.equity;
      const drawdownAbs = (currentEquity === null || currentEquity === undefined || peakEquity === null)
        ? null
        : currentEquity - peakEquity;
      const drawdownPct = (drawdownAbs === null || !peakEquity) ? null : (drawdownAbs / peakEquity) * 100;
      const currentMarginUsage = last.margin_usage_pct;
      const peakMarginUsage = marginUsagePoints.length ? Math.max(...marginUsagePoints) : null;
      const averageMarginUsage = marginUsagePoints.length
        ? marginUsagePoints.reduce((sum, value) => sum + value, 0) / marginUsagePoints.length
        : null;
      const computeDelta = (start, end) => {{
        if (start === null || start === undefined || end === null || end === undefined) return null;
        return end - start;
      }};
      const deltas = {{
        wallet_balance: computeDelta(first.wallet_balance, last.wallet_balance),
        equity: computeDelta(first.equity, last.equity),
        adjusted_equity: computeDelta(first.adjusted_equity, last.adjusted_equity),
        unrealized_pnl: computeDelta(first.unrealized_pnl, last.unrealized_pnl),
        margin_usage_pct: computeDelta(first.margin_usage_pct, last.margin_usage_pct),
      }};
      const values = {{
        wallet_balance: formatAccountValue(last.wallet_balance),
        equity: formatAccountValue(last.equity),
        adjusted_equity: formatAccountValue(last.adjusted_equity),
        unrealized_pnl: formatAccountValue(last.unrealized_pnl, true),
        current_margin_usage_pct: formatAccountValue(currentMarginUsage, false, '%'),
        peak_margin_usage_pct: formatAccountValue(peakMarginUsage, false, '%'),
        average_margin_usage_pct: formatAccountValue(averageMarginUsage, false, '%'),
        exposure: `${{last.position_count ?? 0}} / ${{last.open_order_count ?? 0}}`,
        peak_equity: formatAccountValue(peakEquity),
        drawdown: formatAccountValue(drawdownAbs, true),
      }};
      Object.entries(values).forEach(([key, value]) => {{
        const node = document.querySelector(`[data-account-value="${{key}}"]`);
        if (node) node.textContent = value;
      }});
      ['wallet_balance', 'equity', 'adjusted_equity', 'unrealized_pnl', 'margin_usage_pct'].forEach((key) => {{
        const node = document.querySelector(`[data-account-delta="${{key}}"]`);
        if (node) node.textContent = `Range Δ ${{formatAccountValue(deltas[key], true, key.endsWith('_pct') ? '%' : '')}}`;
      }});
      const ddNode = document.querySelector('[data-account-drawdown-pct]');
      if (ddNode) ddNode.textContent = formatAccountValue(drawdownPct, true, '%');
      const pointCountNode = document.querySelector('[data-account-point-count]');
      if (pointCountNode) pointCountNode.textContent = `${{points.length}} points`;
      const labelNode = document.querySelector('[data-account-window-label]');
      const metricLabels = {{
        equity: 'EQUITY',
        adjusted_equity: 'ADJUSTED EQUITY',
        wallet_balance: 'WALLET',
        unrealized_pnl: 'UNREALIZED PNL',
        margin_usage_pct: 'MARGIN USAGE %',
      }};
      if (labelNode) labelNode.textContent = `${{range}} · ${{metricLabels[metric] || metric.replace('_', ' ').toUpperCase()}} · ${{formatAccountWindowTimestamp(first.timestamp)}} → ${{formatAccountWindowTimestamp(last.timestamp)}}`;
    }}
    let accountMetricsData = [];
    let activeMetric = 'equity';
    let activeRange = '1D';
    function renderAccountChart() {{
      const chartNode = document.getElementById('account-metrics-chart');
      const chartWrapper = document.querySelector('.account-main-chart') || chartNode?.parentElement;
      if (chartNode) {{
        chartNode.innerHTML = buildAccountChartSvg(accountMetricsData, activeMetric);
      }} else if (chartWrapper) {{
        // If the chart node doesn't exist (e.g., was replaced by empty state), recreate it
        const wrapper = document.createElement('div');
        wrapper.id = 'account-metrics-chart';
        wrapper.className = 'account-main-chart';
        wrapper.innerHTML = buildAccountChartSvg(accountMetricsData, activeMetric);
        const emptyNode = chartWrapper.querySelector('.chart-empty');
        if (emptyNode) {{
          emptyNode.replaceWith(wrapper);
        }} else {{
          chartWrapper.innerHTML = '';
          chartWrapper.appendChild(wrapper);
        }}
      }}
      updateAccountOverview(accountMetricsData, activeMetric, activeRange);
    }}
    function buildDashboardApiUrl(endpoint, range, live = false) {{
      const basePath = window.location.pathname.replace(/\\/$/, "");
      const liveQuery = live ? '&live=1' : '';
      return `${{basePath}}${{endpoint}}?range=${{encodeURIComponent(range)}}${{liveQuery}}`;
    }}
    function supportsLiveSeries(range) {{
      return ['1H', '1D', '1W'].includes(range);
    }}
    function getSelectedAccountRange() {{
      const urlRange = new URL(window.location.href).searchParams.get('range');
      if (urlRange) return urlRange;
      const activeButton = document.querySelector('[data-account-range].active');
      if (activeButton?.dataset.accountRange) return activeButton.dataset.accountRange;
      return localStorage.getItem('dashboard.account.range') || '1D';
    }}
    async function loadAccountRange(range) {{
      try {{
        const response = await fetch(buildDashboardApiUrl('/api/dashboard/timeseries', range, supportsLiveSeries(range)), {{ cache: 'no-store' }});
        if (!response.ok) throw new Error(`account range fetch failed: ${{response.status}}`);
        const payload = await response.json();
        accountMetricsData = Array.isArray(payload.account) ? payload.account : [];
        renderAccountChart();
      }} catch (error) {{
        console.error(error);
        renderAccountChart();
      }}
    }}
    function initializeAccountMetrics() {{
      if (!document.getElementById('account-metrics-json')) return;
      accountMetricsData = getAccountMetricsData();
      if (!Array.isArray(accountMetricsData)) return;
      activeMetric = localStorage.getItem(ACCOUNT_METRIC_STORAGE_KEY) || 'equity';
      activeRange = getSelectedAccountRange();
      document.querySelectorAll('[data-account-metric]').forEach((button) => {{
        button.addEventListener('click', () => {{
          activeMetric = button.dataset.accountMetric;
          localStorage.setItem(ACCOUNT_METRIC_STORAGE_KEY, activeMetric);
          document.querySelectorAll('[data-account-metric]').forEach((node) => node.classList.toggle('active', node === button));
          renderAccountChart();
        }});
      }});
      document.querySelectorAll('[data-account-range]').forEach((button) => {{
        button.addEventListener('click', async () => {{
          activeRange = button.dataset.accountRange;
          localStorage.setItem('dashboard.account.range', activeRange);
          document.querySelectorAll('[data-account-range]').forEach((node) => node.classList.toggle('active', node === button));
          await loadAccountRange(activeRange);
        }});
      }});
      document.querySelectorAll('[data-account-metric]').forEach((node) => node.classList.toggle('active', node.dataset.accountMetric === activeMetric));
      document.querySelectorAll('[data-account-range]').forEach((node) => node.classList.toggle('active', node.dataset.accountRange === activeRange));
      if (activeRange === '1D') {{
        renderAccountChart();
      }} else {{
        loadAccountRange(activeRange);
      }}
    }}
    function bindDashboardControls() {{
      const refreshButton = document.getElementById('manual-refresh-button');
      if (refreshButton) {{
        refreshButton.onclick = () => refreshDashboard(true);
      }}
      document.querySelectorAll('[data-section-toggle]').forEach((toggle) => {{
        toggle.onclick = () => {{
          const sectionKey = toggle.dataset.sectionToggle;
          const collapsedSections = new Set(getCollapsedSections());
          if (collapsedSections.has(sectionKey)) {{
            collapsedSections.delete(sectionKey);
          }} else {{
            collapsedSections.add(sectionKey);
          }}
          writeCollapsedSections(Array.from(collapsedSections));
          applyCollapsedSections();
        }};
      }});
      bindCoreLiveRangeControls();
      applyCollapsedSections();
    }}
    function replaceSectionFromDocument(nextDocument, selector) {{
      const current = document.querySelector(selector);
      const replacement = nextDocument.querySelector(selector);
      if (current && replacement) {{
        // Clone instead of moving the node so later sync calls can still read nextDocument.
        current.replaceWith(replacement.cloneNode(true));
      }}
    }}
    function getOpenLiveSupportKeys() {{
      return new Set(
        Array.from(document.querySelectorAll('[data-live-support-card][open]'))
          .map((node) => node.dataset.liveSupportCard)
          .filter(Boolean)
      );
    }}
    function restoreOpenLiveSupportCards(openKeys) {{
      document.querySelectorAll('[data-live-support-card]').forEach((node) => {{
        node.open = openKeys.has(node.dataset.liveSupportCard);
      }});
    }}
    function setRefreshIndicatorState(state, label) {{
      const indicator = document.getElementById('refresh-indicator');
      const indicatorText = document.getElementById('refresh-indicator-text');
      if (!indicator || !indicatorText) return;
      const activeRoom = document.querySelector('[data-dashboard-active-room]')?.dataset.dashboardActiveRoom;
      indicator.classList.toggle('error', state === 'error');
      indicator.classList.toggle('is-manual', state !== 'error' && activeRoom === 'review');
      indicatorText.textContent = (state !== 'error' && activeRoom === 'review') ? 'Manual refresh' : label;
    }}
    async function refreshLiveDashboard(range, force, signal) {{
      let url = buildDashboardApiUrl('/api/dashboard/summary', range, true);
      const version = document.getElementById('core-live-lines-json')?.dataset.chartVersion;
      if (!force && version) url += '&chart_version=' + encodeURIComponent(version);
      const response = await fetch(url, {{ cache: 'no-store', signal }});
      if (!response.ok) throw new Error(`live dashboard refresh failed: ${{response.status}}`);
      const summary = await response.json();
      const nextDocument = new DOMParser().parseFromString(summary.live_html || '', 'text/html');
      const openLiveSupportKeys = getOpenLiveSupportKeys();
      replaceSectionFromDocument(nextDocument, '[data-dashboard-section="status"]');
      replaceSectionFromDocument(nextDocument, '[data-dashboard-section="room-nav"]');
      replaceSectionFromDocument(nextDocument, '[data-dashboard-room-content="live"] .live-risk-band');
      if (!syncCoreLiveChartsFromDocument(nextDocument)) {{
        disposeCoreLiveCharts();
        replaceSectionFromDocument(nextDocument, '[data-dashboard-room-content="live"] .live-core-lines-band');
        syncCoreLiveChartsFromDocument(nextDocument);
      }}
      replaceSectionFromDocument(nextDocument, '[data-dashboard-room-content="live"] .live-support-grid');
      restoreOpenLiveSupportCards(openLiveSupportKeys);
      activeRange = range;
      bindDashboardControls();
      setRefreshIndicatorState('ok', 'Auto refresh 5s');
    }}
    let dashboardRefreshInFlight = null;
    async function refreshDashboard(force = false, destination = null, push = false) {{
      const refreshButton = document.getElementById('manual-refresh-button');
      const activeRoom = document.querySelector('[data-dashboard-active-room]')?.dataset.dashboardActiveRoom;
      if (!force && activeRoom === 'review') return;
      if (!force && document.hidden) return;
      if (dashboardRefreshInFlight && !force) return;
      dashboardRefreshInFlight?.abort();
      const request = new AbortController();
      dashboardRefreshInFlight = request;
      try {{
        if (refreshButton) refreshButton.classList.add('is-refreshing');
        if (!destination && activeRoom === 'live') {{
          await refreshLiveDashboard(getSelectedAccountRange(), force, request.signal);
          return;
        }}
        const url = new URL(destination || window.location.href);
        url.searchParams.set('fragment', '1');
        const res = await fetch(url, {{ cache: 'no-store', signal: request.signal }});
        if (!res.ok) throw new Error(`Dashboard request failed: ${{res.status}}`);
        const html = await res.text();
        const nextDocument = new DOMParser().parseFromString(html, 'text/html');
        const nextRoom = nextDocument.querySelector('[data-dashboard-active-room]');
        if (!nextRoom) throw new Error('Missing dashboard content');
        if (activeRoom === 'live') disposeCoreLiveCharts();
        if (push) window.history.pushState({{}}, '', destination);
        replaceSectionFromDocument(nextDocument, '[data-dashboard-section="status"]');
        replaceSectionFromDocument(nextDocument, '[data-dashboard-section="room-nav"]');
        document.querySelector('[data-dashboard-active-room]').replaceWith(nextRoom);
        initializeAccountMetrics();
        bindDashboardControls();
        if (nextRoom.dataset.dashboardActiveRoom === 'live') {{
          const template = document.getElementById('lazy-echarts');
          if (template) template.replaceWith(template.content.cloneNode(true));
          initializeCoreLiveCharts();
        }}
        if (destination) {{
          const anchor = document.getElementById(window.location.hash.slice(1));
          if (anchor) anchor.scrollIntoView();
          else window.scrollTo(0, 0);
          nextRoom.tabIndex = -1;
          nextRoom.focus({{ preventScroll: true }});
        }}
      }} catch (e) {{
        if (request.signal.aborted) return;
        if (destination) {{
          if (push) window.location.assign(destination);
          else window.location.replace(destination);
          return;
        }}
        console.error(e);
        setRefreshIndicatorState('error', 'Unable to refresh');
      }} finally {{
        if (dashboardRefreshInFlight === request) {{
          dashboardRefreshInFlight = null;
          if (refreshButton) refreshButton.classList.remove('is-refreshing');
        }}
      }}
    }}
    document.addEventListener('click', (event) => {{
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target.closest('a.dashboard-tab[href]');
      if (!link || link.target || link.hasAttribute('download')) return;
      if (link.origin !== location.origin || link.pathname !== location.pathname || location.protocol === 'file:') return;
      event.preventDefault();
      refreshDashboard(true, link.href, link.href !== location.href);
    }});
    window.addEventListener('popstate', () => refreshDashboard(true, location.href));
    document.addEventListener('keydown', (event) => {{
      if (event.metaKey || event.ctrlKey || event.altKey || event.repeat) return;
      const target = event.target;
      if (target && (target.matches('input, textarea, select') || target.isContentEditable)) return;
      if (event.key === 'r' || event.key === 'R') {{
        event.preventDefault();
        refreshDashboard(true);
      }}
    }});
    initializeAccountMetrics();
    window.addEventListener('echarts-ready', initializeCoreLiveCharts);
    window.addEventListener('echarts-unavailable', markCoreLiveChartsUnavailable);
    initializeCoreLiveCharts();
    bindDashboardControls();
    document.addEventListener('visibilitychange', () => {{
      if (!document.hidden) refreshDashboard(false);
    }});
    setInterval(() => refreshDashboard(false), 5000);
  </script>
</body>
</html>""".replace("{{", "{").replace("}}", "}")


def render_dashboard_script_asset() -> str:
    """Return the dashboard JavaScript without the surrounding HTML tags."""

    document = render_dashboard_scripts()
    script_start = document.index("<script>") + len("<script>")
    script_end = document.index("</script>", script_start)
    return document[script_start:script_end].strip() + "\n"
