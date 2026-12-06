'use strict';

const screen = document.querySelector('#screen');
const toolbar = document.querySelector('#toolbar');
const titles = {
  'short-horizon': 'ALETHEIA 短周期研究',
  overview: '系统总览', bitcoin: '比特币现货', gold: '黄金现货报价', derivatives: '永续合约研究',
  macro: '宏观经济', research: '金融因子实验室', forward: 'ALETHEIA Research Terminal V5.0', warehouse: '金融数据仓库', system: '系统监控', micro: 'Micro Quant 模拟组合',
};
const asset = 'BINANCE:SPOT:BTCUSDT';
const dayMs = 86400000;
const state = {
  shortHorizon: {symbol: 'BTC-USDT-SWAP', interval: '5'},
  bitcoin: {interval: '1d', days: 120, limit: 80, offset: 0},
  gold: {interval: '1h', quote_type: 'bid', instrument: 'DUKASCOPY:XAUUSD', offset: 0, limit: 48},
  derivatives: {days: 45, channel: 'oi_archive', limit: 100, offset: 0},
  macro: {series: 'CPIAUCSL', mode: 'archive', days: 365, offset: 0, limit: 90},
  research: {interval: '1d', snapshot: '', column: '', experiment: ''},
  forward: {limit: 90, account: ''},
};
let dispose = [];
let run = 0;
const number = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 5});

function node(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined && text !== null) item.textContent = text;
  return item;
}

function put(parent, ...children) {
  parent.append(...children);
  return parent;
}

function display(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'number') return number.format(value);
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (Array.isArray(value)) return value.join(' · ');
  return String(value);
}

function utc(value) {
  return value ? String(value).replace('T',' ').replace(/(?:\.\d+)?(?:\+00:00|Z)$/,' UTC') : 'UNKNOWN';
}

function isoDay(offset = 0) {
  return new Date(Date.now() + offset * dayMs).toISOString().slice(0,10);
}

function dates(form) {
  return {start: form.start || isoDay(-form.days), end: form.end || isoDay()};
}

function notice(message) {
  return node('div','notice',message);
}

function badge(value) {
  const label = display(value);
  const element = node('span','badge',label);
  element.dataset.tone = /FAIL|BLOCKED|ERROR|TIMEOUT/.test(label) ? 'bad' :
    /PASS|RUNNING|VERIFIED|AVAILABLE|SUCCESS/.test(label) && !/UNVERIFIED|UNAVAILABLE/.test(label)
      ? 'good' : 'warning';
  return element;
}

function panel(title, ...contents) {
  return put(node('section','panel'),node('h2','',title),...contents);
}

function cards(items) {
  return put(node('div','grid'), ...items.map(([label,value,detail]) =>
    put(node('div','metric'),node('p','',label),node('strong','',display(value)),node('small','',detail))));
}

function table(columns, rows, empty = 'NO_DATA · 所选条件暂无记录') {
  if (!rows?.length) return notice(empty);
  const headings = columns.map(([label]) => node('th','',label));
  const body = rows.map(row => put(node('tr'),...columns.map(([, accessor]) => {
    const value = typeof accessor === 'function' ? accessor(row) : row[accessor];
    const td = node('td',typeof value === 'number' ? 'number' : '');
    if (value instanceof Node) td.append(value);
    else td.textContent = display(value);
    return td;
  })));
  return put(node('div','table-wrap'),put(node('table'),put(node('thead'),put(node('tr'),...headings)),
    put(node('tbody'),...body)));
}

async function api(path, params = {}) {
  const query = new URLSearchParams(Object.entries(params).filter(([,value]) => value !== '' && value !== undefined));
  const response = await fetch(path + (query.size ? '?' + query : ''), {cache: 'no-store'});
  if (response.status === 401) {
    location.replace('/terminal/login');
    throw new Error('会话已过期');
  }
  const body = await response.json();
  if (!body.ok) throw new Error(body.error || 'API 查询失败');
  return body;
}

function control(label, value, type, callback, options) {
  const container = node('label','',label);
  const field = node(type === 'select' ? 'select' : 'input');
  field.setAttribute('aria-label', label);
  if (type === 'select') {
    for (const choice of options) {
      const [key,text] = Array.isArray(choice) ? choice : [choice,choice];
      const option = node('option','',text);
      option.value = key;
      field.append(option);
    }
  } else field.type = type;
  field.value = value || '';
  field.addEventListener('change', () => callback(field.value));
  container.append(field);
  return container;
}

function button(label, click) {
  const el = node('button','',label);
  el.type = 'button';
  el.addEventListener('click',click);
  return el;
}

function set(form, field, value) {
  form[field] = value;
  form.offset = 0;
  render();
}

function pager(form, rows, exact) {
  const next = button('下一页',() => {form.offset += form.limit; render();});
  const previous = button('上一页',() => {form.offset = Math.max(0,form.offset-form.limit); render();});
  previous.disabled = !form.offset;
  next.disabled = exact === undefined ? rows.length < form.limit : !exact;
  return put(node('div','line'),previous,next,node('span','fine',`偏移 ${form.offset} · 本页 ${rows.length} 条`));
}

function plot(title, data, config = {}) {
  const {field = 'close', time = 'open_time_utc', candle = false, step = Infinity, unit = ''} = config;
  const rows = data.map(row => ({...row, t: Date.parse(row[time])})).filter(row => Number.isFinite(row.t))
    .sort((left,right) => left.t - right.t);
  if (!rows.some(row => typeof row[field] === 'number' && Number.isFinite(row[field]))) {
    return panel(title,notice('NO_DATA · 所选范围没有可绘制的数据'));
  }
  const chart = node('canvas','chart');
  chart.setAttribute('aria-label',title);
  chart.setAttribute('role','img');
  const legend = node('div','legend','移动指针查看实际观测值');
  let zoom = 1;
  let crosshair = null;
  const wrapper = panel(title,put(node('div','line'),
    button('放大',() => {zoom = Math.min(8, zoom * 1.5); draw();}),
    button('缩小',() => {zoom = Math.max(1, zoom / 1.5); draw();}),
    button('重置',() => {zoom = 1; draw();}),
    node('span','fine',unit)),chart,legend);
  const scale = chart.getContext('2d');

  function draw() {
    const size = chart.getBoundingClientRect();
    if (!size.width || !size.height) return;
    const dpr = devicePixelRatio || 1;
    chart.width = Math.round(size.width * dpr);
    chart.height = Math.round(size.height * dpr);
    scale.scale(dpr,dpr);
    const width = size.width, height = size.height;
    const view = rows.slice(-Math.max(2,Math.ceil(rows.length/zoom)));
    const visible = view.filter(row => typeof row[field] === 'number' && Number.isFinite(row[field]));
    if (!visible.length) return;
    const xs = visible.map(row => row.t);
    const ys = visible.flatMap(row => candle ? [row.low,row.high] : [row[field]]);
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    const minY = Math.min(...ys), maxY = Math.max(...ys);
    const left = 9, right = Math.max(100,width-69), top = 14, bottom = height - (candle ? 47 : 27);
    const graphHeight = bottom - top;
    const pad = Math.max(1e-8,(maxY-minY)*.06,Math.abs(maxY)*.00001);
    const xx = t => minX === maxX ? (left+right)/2 : left+5+(t-minX)/(maxX-minX)*(right-left-10);
    const yy = value => bottom - (value-minY+pad)/(maxY-minY+2*pad)*graphHeight;
    scale.font = '10px ui-monospace, monospace';
    scale.lineWidth = 1;
    for (let i=0;i<=4;i++) {
      const y = top + graphHeight * i / 4;
      scale.strokeStyle = '#293746'; scale.beginPath(); scale.moveTo(left,y); scale.lineTo(right,y); scale.stroke();
      scale.fillStyle = '#9aabc1'; scale.fillText(number.format(maxY+pad-(maxY-minY+2*pad)*i/4),right+4,y+4);
    }
    for (let i=0;i<3;i++) {
      const stamp = minX+(maxX-minX)*i/2;
      scale.fillStyle = '#9aabc1';
      const label = new Date(stamp).toISOString().slice(5,16).replace('T',' ');
      scale.fillText(label,Math.min(right-55,xx(stamp)),height-5);
    }
    let previous;
    const topVolume = Math.max(0,...visible.map(row => row.volume ?? 0));
    for (const row of view) {
      if (!Number.isFinite(row[field])) { previous = undefined; continue; }
      const x = xx(row.t), y = yy(row[field]);
      if (candle) {
        const color = row.close >= row.open ? '#43c99a' : '#d86a73';
        const body = Math.max(2,Math.min(12,(right-left)/visible.length*.68));
        scale.strokeStyle = color; scale.fillStyle = color;
        scale.beginPath(); scale.moveTo(x,yy(row.low)); scale.lineTo(x,yy(row.high)); scale.stroke();
        scale.fillRect(x-body/2,Math.min(yy(row.open),y),body,Math.max(1,Math.abs(yy(row.open)-y)));
        if (topVolume && Number.isFinite(row.volume)) {
          scale.globalAlpha = .55;
          const bar = 16*row.volume/topVolume;
          scale.fillRect(x-body/2,height-17-bar,body,bar);
          scale.globalAlpha = 1;
        }
      } else {
        scale.strokeStyle = '#d1b477'; scale.fillStyle = '#d1b477';
        if (previous && row.t-previous.t <= step) {
          scale.beginPath(); scale.moveTo(previous.x,previous.y); scale.lineTo(x,y); scale.stroke();
        }
        scale.fillRect(x-1,y-1,2,2);
        previous = {x,y,t:row.t};
      }
    }
    if (crosshair !== null) {
      const nearest = visible.reduce((best,row) => Math.abs(xx(row.t)-crosshair)<Math.abs(xx(best.t)-crosshair) ? row : best);
      const x = xx(nearest.t), y = yy(nearest[field]);
      scale.strokeStyle = '#9aabc1'; scale.setLineDash([4,4]); scale.beginPath();
      scale.moveTo(x,top); scale.lineTo(x,bottom); scale.moveTo(left,y); scale.lineTo(right,y); scale.stroke();
      scale.setLineDash([]);
      legend.textContent = candle
        ? `${utc(nearest[time])} · O ${display(nearest.open)} H ${display(nearest.high)} L ${display(nearest.low)} C ${display(nearest.close)} · 量 ${display(nearest.volume)}`
        : `${utc(nearest[time])} · ${display(nearest[field])} ${unit}`;
    }
  }
  chart.addEventListener('pointermove', event => {crosshair = event.offsetX; draw();});
  chart.addEventListener('pointerleave',() => {crosshair = null; draw(); legend.textContent='移动指针查看实际观测值';});
  const observer = new ResizeObserver(draw);
  observer.observe(chart);
  dispose.push(() => observer.disconnect());
  return wrapper;
}

const marketColumns = [
  ['UTC 开盘',r => utc(r.open_time_utc)],['开','open'],['高','high'],['低','low'],['收','close'],
  ['量','volume'],['报价','quote_type'],['质量',r => badge(r.quality_status)],
];
const coverageColumns = [
  ['来源','source'],['资产','instrument'],['种类','data_type'],['频率','frequency'],
  ['开始',r => utc(r.first_day)],['结束',r => utc(r.last_day)],['条数','rows'],['状态',r => badge(r.status)],
];
const jobsColumns = [
  ['任务','task'],['状态',r => badge(r.status)],['开始 UTC',r => utc(r.started)],['结束 UTC',r => utc(r.finished)],
  ['详情','detail'],
];

async function overview() {
  const [health,summary,coverage,sources] = await Promise.all([
    api('/health'),api('/system/status'),api('/data/coverage'),api('/data/sources'),
  ]);
  const s = summary.data, r = s.resources;
  const age = s.scheduler_heartbeat ? (Date.now() - Date.parse(s.scheduler_heartbeat))/1000 : null;
  return [
    cards([
      ['API 版本',health.data.version,`健康检查 ${health.data.status.toUpperCase()}`],
      ['调度心跳',age === null ? 'UNKNOWN' : age > 180 ? 'STALE' : 'AVAILABLE',utc(s.scheduler_heartbeat)],
      ['CPU',r?.cpu_percent == null ? 'UNAVAILABLE' : r.cpu_percent+'%',utc(r?.timestamp)],
      ['内存',r?.memory_percent == null ? 'UNAVAILABLE' : r.memory_percent+'%','系统使用率'],
      ['磁盘余量',r?.disk_free_percent == null ? 'UNAVAILABLE' : r.disk_free_percent+'%','金融存储所在卷'],
      ['备份副本',s.backup_count,'恢复状态见本机验收'],
    ]),
    put(node('div','split'),panel('数据覆盖',table([
      ['资产',r=>r.instrument?.replace('BINANCE:USDM:BTCUSDT:PERPETUAL','BTCUSDT 永续')
          .replace('BINANCE:SPOT:BTCUSDT','BTC/USDT 现货').replace('DUKASCOPY:XAUUSD','XAU/USD')],
      ['频率','frequency'],['最新数据',r=>utc(r.last_day)],['条数','rows'],['状态',r=>badge(r.status)],
    ],coverage.data)),
      panel('数据源',table([['来源','source'],['自动采集','automatic'],['状态',r=>badge(r.status)],
        ['条件','blocked_reason']],sources.data))),
    panel('最近任务',table(jobsColumns,s.recent_jobs)),
    notice(`数据质量报告：${s.data_quality?.status || 'UNAVAILABLE'} · ${utc(s.data_quality?.checked_at)}`),
  ];
}

async function bitcoin() {
  const f = state.bitcoin;
  const range = dates(f);
  toolbar.append(
    control('行情周期',f.interval,'select',v=>set(f,'interval',v),[['1d','日线'],['1h','小时线'],['1m','分钟样本']]),
    control('开始 UTC',range.start,'date',v=>set(f,'start',v)), control('结束 UTC',range.end,'date',v=>set(f,'end',v)),
  );
  const [paged, latest, covering] = await Promise.all([
    api('/market/ohlcv',{instrument_id:asset,interval:f.interval,limit:f.limit,offset:f.offset,...range}),
    api('/market/latest',{instrument_id:asset,interval:f.interval}),api('/data/coverage'),
  ]);
  const step = {'1d':dayMs,'1h':3600000,'1m':60000}[f.interval];
  const value = latest.data[0];
  const cover = covering.data.find(row => row.source==='binance' && row.frequency===f.interval);
  const change = value ? `${display((value.close/value.open-1)*100)}%` : '—';
  const recent = value && Date.now()-Date.parse(value.close_time_utc)>Math.max(step*2,300000);
  return [
    cards([['最近已收盘',value?.close,utc(value?.close_time_utc)],['柱内变化',change,'收盘相对开盘'],
      ['现货来源','Binance','BTC/USDT · Spot'],['数据状态',recent?'STALE':cover?.status || 'NO_DATA',
        `缺口统计 ${display(cover?.missing)}`]]),
    plot('BTC/USDT · 现货 K 线与成交量',paged.data,{candle:true,unit:'USDT · 成交量 BTC',step}),
    panel('真实现货行情',pager(f,paged.data,paged.meta.has_more),table(marketColumns,paged.data)),
  ];
}

async function gold() {
  const f=state.gold;
  const assets=(await api('/data/assets')).data.filter(a=>a.symbol==='XAU/USD' &&
    (a.instrument_id==='DUKASCOPY:XAUUSD' || a.local_display));
  toolbar.append(
    control('供应商标的',f.instrument,'select',v=>set(f,'instrument',v),assets.map(a=>[a.instrument_id,a.provider])),
    control('周期',f.interval,'select',v=>set(f,'interval',v),[['1h','小时线'],['1d','日线'],['1m','分钟样本']]),
    control('报价方向',f.quote_type,'select',v=>set(f,'quote_type',v),['bid','ask','mid','trade']),
  );
  const response=await api('/data/gold',f);
  const vendor=assets.find(a=>a.instrument_id===f.instrument);
  return [
    notice(`${response.meta.status} · DATA LIMITED · ${response.meta.collection}`),
    cards([['供应商',vendor?.provider,'独立现货报价源'],['报价方向',f.quote_type.toUpperCase(),'USD / 金衡盎司'],
      ['时间覆盖',utc(response.meta.last),utc(response.meta.first)],
      ['交易日历',vendor?.calendar_evidence?'VERIFIED':'UNKNOWN',vendor?.trading_hours || vendor?.timezone]]),
    plot('XAU/USD · 已有实际样本',response.data,{candle:true,unit:'USD / 金衡盎司'}),
    panel('历史报价',pager(f,response.data,response.meta.has_more),table(marketColumns,response.data)),
  ];
}

async function derivatives() {
  const f=state.derivatives;
  const range=dates(f);
  toolbar.append(
    control('持仓量渠道',f.channel,'select',v=>set(f,'channel',v),[
      ['oi_archive','Vision 历史归档'],['oi_history','REST 5 分钟统计'],['oi_snapshot','REST 快照']]),
    control('开始 UTC',range.start,'date',v=>set(f,'start',v)),control('结束 UTC',range.end,'date',v=>set(f,'end',v)),
  );
  const options={...range,mode:'historical',limit:f.limit,offset:f.offset};
  const [funding,oi,sourceList]=await Promise.all([
    api('/data/futures/funding',options),api('/data/futures/open-interest',{...options,channel:f.channel}),api('/data/sources'),
  ]);
  const source=sourceList.data.find(item=>item.source==='binance_futures');
  return [
    notice(`BINANCE:USDM:BTCUSDT:PERPETUAL · 历史模式 · REST ${source?.rest_status || 'UNKNOWN'} · ${source?.blocked_reason || ''}`),
    put(node('div','split'),
      plot('资金费率',funding.data,{field:'funding_rate_fraction',time:'event_time_utc',step:dayMs,unit:'每次结算比例'}),
      plot('未平仓量',oi.data,{field:'open_interest_btc',time:'event_time_utc',step:10*60000,unit:'BTC'})),
    panel('资金结算事件',pager(f,funding.data,funding.meta.has_more || oi.meta.has_more),
      table([['事件 UTC',r=>utc(r.event_time_utc)],['结算比例','funding_rate_fraction'],['间隔（小时）','funding_interval_hours'],
        ['可见证据','availability_precision'],['本机可见 UTC',r=>utc(r.available_at_utc)],['版本','data_version']],funding.data)),
    panel('持仓量归档及快照',table([['供应商标签 UTC',r=>utc(r.event_time_utc)],['基础量 BTC','open_interest_btc'],
      ['名义额 USDT','open_interest_value_usdt'],['渠道','source_channel'],['可见精度','availability_precision'],
      ['时标含义','time_semantics']],oi.data)),
  ];
}

async function macro() {
  const f=state.macro;
  const range=dates(f);
  const series=(await api('/data/macro/series')).data;
  toolbar.append(
    control('宏观序列',f.series,'select',v=>set(f,'series',v),series.map(r=>r.instrument)),
    control('查询模式',f.mode,'select',v=>set(f,'mode',v),[
      ['archive','归档和修订'],['strict','严格时点'],['estimated','日频保守估算']]),
    control('开始 UTC',range.start,'date',v=>set(f,'start',v)),control('结束 UTC',range.end,'date',v=>set(f,'end',v)),
  );
  const values=await api('/data/macro',{...range,series:f.series,mode:f.mode==='archive'?'archive':'point_in_time',
    daily_estimates:f.mode==='estimated',offset:f.offset,limit:f.limit});
  const meta=series.find(row=>row.instrument===f.series);
  const datesSeen=new Set();
  const curve=values.data.filter(r=>!datesSeen.has(r.observation_date) && datesSeen.add(r.observation_date));
  return [
    cards([['序列',f.series,meta?.frequency],['归档修订',meta?.revisions,'按 ALFRED 版本时间'],
      ['严格可用',meta?.strict_rows,'经已验证发布时间及版本约束'],['估算可用',meta?.estimated_rows,'仅适用于日频研究']]),
    plot(f.series+' · 实际观测',curve,{field:'value',time:'observation_date',step:dayMs*(meta?.frequency==='monthly'?35:4)}),
    panel('观测与版本',pager(f,values.data,values.meta.has_more),
      table([['观测日','observation_date'],['数值','value'],['版本起日','realtime_start'],['修订截止','realtime_end'],
        ['真实发布 UTC',r=>utc(r.release_time_utc)],['估算可见 UTC',r=>utc(r.estimated_available_at_utc)],
        ['可见规则','point_in_time_precision']],values.data)),
  ];
}

async function research() {
  const f=state.research;
  const [catalog,experiments,registry]=await Promise.all([
    api('/research/factors',{interval:f.interval}),api('/research/experiments'),api('/research/datasets'),
  ]);
  const snapshots=catalog.snapshots || [];
  const activeSnapshot=snapshots.find(item=>item.id===f.snapshot);
  const columns=activeSnapshot?.columns || catalog.data.flatMap(entry=>entry.columns);
  const activeColumn=columns.includes(f.column) ? f.column : activeSnapshot?.columns[0] || '';
  toolbar.append(control('Gold 周期',f.interval,'select',v=>{f.snapshot='';set(f,'interval',v);},[
    ['1d','日线'],['1h','小时线']]));
  if (snapshots.length) {
    toolbar.append(control('因子快照',f.snapshot,'select',v=>{f.column='';set(f,'snapshot',v);},
      [['','选择快照'],...snapshots.map(x=>[x.id,x.id.slice(0,12)+' · '+x.rows+' 条'])]));
  }
  toolbar.append(control('因子列',activeColumn,'select',v=>set(f,'column',v),[['','选择因子'],...columns]));
  if (experiments.data.length) {
    toolbar.append(control('研究实验',f.experiment || experiments.data[0].id,'select',v=>set(f,'experiment',v),
      experiments.data.map(x=>[x.id,x.id.slice(0,16)])));
  }
  const selected=f.experiment || experiments.data[0]?.id;
  const detail=selected ? (await api('/research/experiments',{id:selected})).data : null;
  const tests=detail?.runs?.flatMap(r=>r.series.map(x=>({interval:r.interval,factor:x.factor,
    horizon:x.horizon,n:x.splits.test.forward.n,pearson:x.splits.test.pearson.ic,rank:x.splits.test.spearman.ic,
    p:x.splits.test.spearman.p_holm,train:r.bounds.train.start,validation:r.bounds.validation.start,
    test:r.bounds.test.start,end:r.bounds.test.end_exclusive}))) || [];
  let factSeries=null;
  if (activeSnapshot && activeColumn) {
    try {
      factSeries=(await api('/research/factor-series',{snapshot_id:f.snapshot,column:activeColumn,interval:f.interval,limit:200,end:activeSnapshot.latest.slice(0,10)})).data;
    } catch (err) {
      factSeries=notice('UNAVAILABLE · '+err.message);
    }
  }
  const significant=tests.filter(row=>typeof row.p==='number' && row.p<=detail.spec.parameters.alpha);
  const summary=detail?.spec?.study==='btc_relative_price_momentum'
    ? `BTC 首轮动量研究 · ${tests.length} 个预设组合。样本外 Rank IC 通过 Holm 联合校正的组合数为 ${significant.length}。显著负相关仅提供弱秩反转证据。扣除成本后的收益尚未经验证。`
    : '当前评价采用单资产时间序列；独立样本外资格以研究数据登记为准。';
  return [
    notice(summary),
    panel('样本外 Pearson IC 与 Rank IC',
      table([['周期','interval'],['因子','factor'],['预测期','horizon'],['样本数','n'],['Pearson','pearson'],
        ['Rank IC','rank'],['Holm p','p'],['训练起点 UTC',r=>utc(r.train)],['验证起点 UTC',r=>utc(r.validation)],
        ['样本外起点 UTC',r=>utc(r.test)],['结束 UTC',r=>utc(r.end)]],tests)),
    ...(factSeries instanceof Node?[factSeries]:factSeries?[plot('快照因子值',factSeries,{field:activeColumn,step:f.interval==='1h'?3600000:dayMs})]:[]),
    panel('已注册因子',table([['因子','id'],['分类','category'],['公式','formula'],
      ['参数',r=>JSON.stringify(r.parameters)],['输入','data_requirements'],['预热','lookback_period'],['版本','version']],catalog.data)),
    panel('研究数据使用登记',table([['资产','instrument'],['频率','frequency'],['用途','purpose'],
      ['开始 UTC',r=>utc(r.start)],['结束 UTC',r=>utc(r.end)],['独立资格','evaluation_eligibility']],registry.data)),
  ];
}

async function warehouse() {
  const response=await api('/data/warehouse');
  return [
    cards(response.data.layers.map(row=>[row.layer,`${display(row.bytes/1048576)} MiB`,`${row.files} 文件`])),
    panel('数据集覆盖',table(coverageColumns,response.data.coverage)),
    notice(`SQLite 元数据：${response.data.sqlite_readable?'AVAILABLE':'UNAVAILABLE'}`),
  ];
}

async function system() {
  const [status, jobs, quality]=await Promise.all([api('/system/status'),api('/jobs/history',{limit:30}),api('/data/quality')]);
  const s=status.data,r=s.resources;
  return [
    cards([['API',s.api_service,s.api_response_ms == null?'延迟 UNKNOWN':s.api_response_ms+' ms'],
      ['调度心跳',s.scheduler_heartbeat?'已记录':'UNKNOWN',utc(s.scheduler_heartbeat)],
      ['CPU',r?.cpu_percent==null?'UNAVAILABLE':r.cpu_percent+'%','实时本机采样'],
      ['内存',r?.memory_percent==null?'UNAVAILABLE':r.memory_percent+'%','系统使用率'],
      ['磁盘余量',r?.disk_free_percent==null?'UNAVAILABLE':r.disk_free_percent+'%','金融存储所在卷'],
      ['备份副本',s.backup_count,'独立恢复状态需实际演练']]),
    panel('任务与失败明细',table(jobsColumns,jobs.data)),
    notice(`数据质量：${quality.data.status} · ${utc(quality.data.checked_at)} · CI 状态需核对相同提交的 GitHub 运行`),
  ];
}

async function microCommand(path, body, key = crypto.randomUUID()) {
  const response = await fetch(path, {
    method: 'POST', cache: 'no-store',
    headers: {'Content-Type': 'application/json', 'X-Idempotency-Key': key},
    body: JSON.stringify(body),
  });
  const responseBody = await response.json();
  if (!responseBody.ok) throw new Error(responseBody.error || '模拟控制失败');
  return responseBody.data;
}

function microAction(label, path, payload, feedback, {preview = false} = {}) {
  const result = button(label, async () => {
    result.disabled = true;
    feedback.textContent = '处理中…';
    try {
      pending ||= {key: crypto.randomUUID(), body: payload()};
      const response = await microCommand(path, pending.body, pending.key);
      pending = null;
      const refusal = response.flows?.find(event => event.type === 'REJECT');
      if (preview) {
        const margin = response.plans?.map(plan => plan.margin).join(' / ');
        const costs = response.cost_scenarios?.map(sc => ['LOW','BASE','HIGH']
          .map(key => number.format(Number(sc[key].round_trip))).join(' / ')).join(' ｜ ');
        feedback.textContent = response.decision === 'ALLOW'
          ? `ALLOW · 保证金 ${margin} USDT · 各腿往返成本低/基准/高 ${costs} USDT · 压力净盈亏 ${display(response.stress.net_pnl)} USDT`
          : `REJECT · ${response.reason}`;
      } else if (refusal) feedback.textContent = refusal.reason;
      else await render();
    } catch (error) {
      if (error instanceof TypeError) feedback.textContent = '连接中断。再次点击会重试同一请求。';
      else {
        pending = null;
        feedback.textContent = error.message;
      }
    } finally {
      result.disabled = false;
    }
  });
  let pending = null;
  return result;
}

async function micro() {
  const [current, history, events] = await Promise.all([
    api('/micro/status'), api('/micro/history'), api('/micro/events', {limit: 20}),
  ]);
  const data = current.data;
  const feedback = node('div','notice micro-feedback');
  feedback.setAttribute('role', 'status');
  if (!data.account) {
    const fields = {budget: '200', rate: '', source: ''};
    return [panel('配置独立模拟账户',
      notice('使用明确标注的假设输入启动隔离模拟。汇率用于初始换算及同口径报告。'),
      put(node('div','toolbar'),
        control('初始本金 CNY（100–300）', fields.budget, 'number', value => fields.budget = value),
        control('1 USDT 对应 CNY', fields.rate, 'number', value => fields.rate = value),
        control('汇率来源或假设说明', fields.source, 'text', value => fields.source = value)),
      microAction('配置模拟账户', '/micro/configure', () => ({
        initial_cny: fields.budget, evidence: 'SYNTHETIC',
        fx: {cny_per_usdt: fields.rate, observed_at: new Date().toISOString(), source: fields.source},
      }), feedback), feedback)];
  }
  const account = data.account;
  const session = data.session;
  const active = session && !['ENDED','LIQUIDATED'].includes(session.status);
  const timeline = session ? (await api('/micro/timeline',{session:session.id})).data.map(point => ({
    ...point, equity:Number(point.equity), drawdown:Number(point.drawdown)*100,
  })) : [];
  const form = {minutes: '150', mode: 'CASH_ONLY', margin: '80', loss: '5', cost: '2', trades: '10'};
  const controls = node('div','toolbar');
  if (!active) {
    put(controls,
      control('时长分钟（120–180）',form.minutes,'number',value => form.minutes = value),
      control('分配模式',form.mode,'select',value => form.mode = value,
        [['CASH_ONLY','现金'],['AUTO','自动'],['MANUAL','手动'],['SINGLE_ASSET','单资产'],
          ['MULTI_ASSET','多资产'],['HEDGED_PORTFOLIO','对冲']]),
      control('保证金上限 %',form.margin,'number',value => form.margin = value),
      control('会话回撤上限 %',form.loss,'number',value => form.loss = value),
      control('会话费用预算 %',form.cost,'number',value => form.cost = value),
      control('订单数量上限',form.trades,'number',value => form.trades = value),
      microAction('启动模拟会话','/micro/start',() => ({minutes: Number(form.minutes), mode: form.mode,
        limits: {max_margin_fraction: Number(form.margin)/100, session_loss: Number(form.loss)/100,
          max_cost: Number(form.cost)/100, max_trades: Number(form.trades)}}),feedback));
  } else {
    for (const [label, action] of [['暂停','pause'],['复核并恢复','resume'],['尝试平仓','close'],['结束会话','end']]) {
      controls.append(microAction(label, '/micro/session/'+action, () => ({}), feedback));
    }
  }
  const previewFeedback = node('div','notice micro-feedback');
  previewFeedback.setAttribute('role','status');
  const preview = {btc: '0', eth: '0', direction: 'LONG', market: 'SPOT'};
  const positionRows = Object.entries(data.positions).map(([id,p]) => ({id,...p,...data.position_metrics[id]}));
  const fillRows = events.data.flatMap(event => event.flows.map(flow => ({at: event.utc,...flow})))
    .filter(item => item.type !== 'STATE').slice(0,30);
  const rows = history.data.map(item => ({...item.performance, id: item.session.id, status: item.status}));
  const range = data.performance && active ? node('p','muted') : null;
  if (range) {
    const update = () => {
      const seconds = Math.max(0,Math.floor((Date.parse(data.performance.deadline)-Date.now())/1000));
      range.textContent = `剩余 ${Math.floor(seconds/60)} 分钟 ${seconds%60} 秒`;
    };
    update();
    const timer = setInterval(update,1000);
    dispose.push(() => clearInterval(timer));
  }
  return [
    panel('模拟账户',cards([
      ['账户净值 USDT',account.equity,`初始汇率口径 ${data.equity_cny_at_initial_rate} CNY`],
      ['可用 USDT',account.available,`风险储备 ${account.risk_reserve}`],
      ['保证金 USDT',account.used_margin,`待成交预留 ${account.pending}`],
      ['未实现盈亏 USDT',account.unrealized,`累计费用 ${account.fees}`],
      ['总 / 净敞口 USDT',`${account.gross} / ${account.net}`,`有效杠杆 ${display(account.gross_leverage)}`],
      ['数据与会话',data.status,`${data.evidence} · 行情 ${data.data_readiness} · Beta UNKNOWN`],
    ])),
    panel('会话控制',controls,...(range ? [range] : []),feedback),
    panel('组合风险预览',
      put(node('div','toolbar'),
        control('BTC 计划名义 USDT',preview.btc,'number',value => preview.btc = value),
        control('ETH 计划名义 USDT',preview.eth,'number',value => preview.eth = value),
        control('市场类型',preview.market,'select',value => preview.market = value,
          [['SPOT','现货'],['PERP','永续']]),
        control('ETH 方向',preview.direction,'select',value => preview.direction = value,
          [['LONG','多'],['SHORT','空']])),
      microAction('预览组合','/micro/preview',() => ({legs: [
        [`BINANCE:${preview.market}:BTCUSDT`,preview.btc,'LONG'],
        [`BINANCE:${preview.market}:ETHUSDT`,preview.eth,preview.direction],
      ].filter(([,size]) => Number(size) > 0).map(([instrument,notional,direction]) =>
        ({instrument,notional,direction,leverage:1}))}),previewFeedback,{preview:true}),previewFeedback),
    panel('持仓',table([['资产', 'id'],['方向',row => row.plan.leg.direction],['数量','quantity'],
      ['入场价','entry'],['逐仓保证金','margin'],['名义敞口','notional'],['未实现盈亏','unrealized'],
      ['设定杠杆',row => row.plan.leg.leverage]],positionRows,'空仓')),
    plot('本次会话净值',timeline,{time:'at',field:'equity',unit:'USDT · UTC'}),
    plot('本次会话回撤',timeline,{time:'at',field:'drawdown',unit:'% · UTC'}),
    panel('风险与成交记录',table([['UTC',row => utc(row.at)],['类型','type'],['资产','instrument'],
      ['价格','price'],['成交费用','fee'],['原因','reason']],fillRows,'暂无记录')),
    panel('历史会话',table([['会话','id'],['状态','status'],['净盈亏 USDT','net_pnl'],
      ['最大回撤','max_drawdown'],['费用 USDT','cost'],['成交','fills']],rows,'暂无历史会话')),
  ];
}

function pct(value) {
  return value === null || value === undefined ? 'N/A' : number.format(Number(value)*100)+'%';
}

async function forward() {
  const form=state.forward;
  const {data}=await api('/research/forward/status',{limit:form.limit});
  const activation=data.activation || {};
  const rows=data.accounts;
  const account=rows.find(r=>r.id===form.account) || rows.find(r=>r.market==='BTC' &&
    r.track==='REFERENCE_MODEL' && r.strategy==='DTS-001' && r.side_bps==='15');
  const markets=Object.entries(data.market).map(([market,v])=>({market,...v}));
  const marks=(account?.marks || []).map(row=>({...row,nav:Number(row.nav),drawdown:Number(row.drawdown)*100}));
  toolbar.append(control('UTC 净值视图',String(form.limit),'select', value=>set(form,'limit',Number(value)),
    [['30','30 日'], ['90','90 日'], ['180','180 日']]));
  if (rows.length) toolbar.append(control('查看虚拟账户',account?.id,'select',value=>set(form,'account',value),
    rows.map(row=>[row.id,row.id])));
  const benchmarkRows=(group)=>rows.filter(r=>r.group===group && r.side_bps==='15');
  const benchmarkColumns=[['市场','market'],['轨道','track'],['规则','strategy'],['投入 USDT','contributions'],
    ['期末 USDT',row=>row.metrics?.terminal_mark ?? 'N/A'],['TWR',row=>pct(row.metrics?.twr)],
    ['XIRR',row=>pct(row.metrics?.xirr)],['回撤',row=>pct(row.metrics?.max_drawdown)],
    ['净盈亏 USDT',row=>row.metrics?.net_profit ?? 'N/A']];
  const attributionRows=markets.map(row=>({market:row.market,...row.alpha_beta}));
  const rolling=markets.find(v=>v.market==='BTC')?.alpha_beta.rolling?.['90']?.points || [];
  return [
    cards([['研究判定',data.verdict,'沿用 DTS-001 冻结协议'],
      ['正式有效日',data.strict_forward_days,`缺口 ${data.major_gaps} · REPLAY ${data.replay_days || 0} 日`],
      ['任务运行',data.scheduled?'配置允许':'DISABLED','生产切换需独立授权']]),
    panel('Forward Research',cards([
      ['激活时间',activation.activated_at?utc(activation.activated_at):'NOT_STARTED',activation.mode || 'N/A'],
      ['合格日 / 目标',activation.first_eligible_session || 'N/A',activation.target_date || 'N/A'],
      ['前向协议',data.registration_id?data.registration_id.slice(0,12):'N/A',data.protocol_hash || 'N/A']]),
      table([['市场','market'],['数据','data_status'],['决策 UTC',r=>r.decision?.recorded_at?utc(r.decision.recorded_at):'N/A'],
        ['DTS-001 信号',r=>r.decision?.target===1?'LONG':r.decision?.target===0?'FLAT':'NO_TRADE'],
        ['原因',r=>r.decision?.target===null?'WARMUP_INSUFFICIENT':r.last_error?.reason || (r.decision?'—':'无冻结决策')],
        ['30 日等效区块','equivalent_blocks']],
        markets,'NOT_STARTED · 尚无正式或隔离观察')),
    panel('Paper Portfolio',table([['账户','id'],['币种','currency'],['现金','cash'],['数量','position'],
      ['完整往返','completed_round_trips'],['状态','status']],rows,'N/A · 暂无虚拟账户')),
    plot(account?`净值 · ${account.id}`:'虚拟账户净值',marks,{time:'date',field:'nav',unit:'USDT · UTC',step:dayMs}),
    plot('虚拟账户回撤',marks,{time:'date',field:'drawdown',unit:'% · UTC',step:dayMs}),
    panel('账户流水',table([['UTC 日期','date'],['净值 USDT','nav'],['现金流 USDT','flow'],['累计费','fee_paid'],
      ['未实现盈亏','unrealized_pnl'],['已实现盈亏','realized_pnl']],marks.slice(-30),'N/A · 无估值记录')),
    panel('Benchmark Lab · 固定本金',table(benchmarkColumns,benchmarkRows('FIXED_CAPITAL'),'N/A')),
    panel('Benchmark Lab · 等周现金流',table(benchmarkColumns,benchmarkRows('MATCHED_WEEKLY'),'N/A')),
    panel('Alpha/Beta Lab',table([['市场','market'],['市场代理','proxy'],['日 Alpha','alpha_daily'],['Beta','beta'],
      ['Alpha / Beta CI',r=>r.inference?`${r.inference.alpha_ci.join(' / ')} · ${r.inference.beta_ci.join(' / ')}`:'N/A'],
      ['R²','r_squared'],['残差日波动','residual_daily_volatility'],['样本','n']],attributionRows,'N/A · 无配对收益'),
      table([['候选','factor_id'],['研究状态','status'],['实证','trial_status'],
        ['约束','known_limitations']],data.candidate_factors)),
    plot('BTC 90 日滚动 Beta',rolling,{time:'last',field:'beta',unit:'Beta · UTC'}),
    plot('BTC 90 日滚动 Alpha',rolling,{time:'last',field:'alpha_daily',unit:'日截距 · UTC'}),
    panel('Cost & Risk',notice('主参考成本 15 bp 单边／30 bp 往返。在线轨另记录观察到的价差。现货强平距离 N/A。'),
      table([['档位 CNY','initial_cny'],['可用 USDT','converted_usdt'],['执行状态','status']],data.small_cny),
      notice(data.capital_100+' · '+data.capital_feasibility)),
    panel('Evidence & System Health',cards([['账本尾哈希',data.ledger?.head_hash || 'N/A',data.ledger?.anchor_status || 'N/A'],
      ['黄金','BLOCKED','缺合规连续工具数据'],['备份锚点','LOCAL_HASH_CHAIN_ONLY','本机 CLI 可独立复验快照']]),
      table([['市场','market'],['UTC 日','session'],['轨道','track'],['原因','reason']],data.gaps || [],'暂无记录')),
  ];
}

async function shortHorizon() {
  const form = state.shortHorizon;
  const {data} = await api('/research/microstructure/status', {symbol: form.symbol, interval: form.interval});
  const clock = ms => ms ? utc(new Date(ms).toISOString()) : 'N/A';
  const feed = Object.entries(data.feed).flatMap(([symbol, channels]) =>
    Object.entries(channels).map(([channel, row]) => ({symbol, channel, ...row})));
  const books = Object.entries(data.books).map(([symbol, row]) => ({symbol, ...row}));
  const accounts = Object.entries(data.paper.accounts || {}).map(([name, row]) => ({name, ...row}));
  const tests = data.study?.splits?.holdout || [];
  toolbar.append(
    control('OKX 产品', form.symbol, 'select', value => set(form, 'symbol', value), data.markets),
    control('聚合周期', form.interval, 'select', value => set(form, 'interval', value),
      [['5','5s'],['60','1m'],['300','5m'],['900','15m']]),
    button('导出 JSON', () => {
      const link = document.createElement('a');
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: 'application/json'}));
      link.href = url;
      link.download = 'aletheia-v51-research.json';
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }),
  );
  const chart = data.bars.filter(row => row.status === 'VERIFIED').map(row =>
    ({time: new Date(row.end_ms).toISOString(), close: Number(row.close)}));
  return [
    cards([['采集证据',data.status,'OKX 公共现货与永续 · '+data.version],['统计状态',data.research_status,'主预测期 30 秒'],
      ['资金可行性',data.capital_status,data.fee_status],['模拟账本',data.paper.status,'PAPER · LIVE DISABLED']]),
    panel('Market Data Monitor', table([['产品','symbol'],['频道','channel'],['质量','status'],
      ['事件 UTC',row=>clock(row.event_ms)],['接收 UTC',row=>clock(row.received_ms)],['延迟 ms','lag_ms']],feed),
      table([['产品','symbol'],['盘口序列','sequence'],['价差 USDT','spread'],['买档','bid_levels'],['卖档','ask_levels']],books),
      table([['数据状态','name'],['事件数','count']],Object.entries(data.coverage).map(([name,count])=>({name,count})))),
    plot('多周期收盘价',chart,{time:'time',field:'close',unit:'USDT · UTC',step:Number(form.interval)*1000}),
    panel('多周期数据质量',table([['截止 UTC',row=>clock(row.end_ms)],['状态','status'],
      ['成交来源','trade_source'],['收盘价','close'],['成交笔数','count']],data.bars.slice(-20))),
    panel('Alpha Lab',table([['产品','symbol'],['决策 UTC',row=>clock(row.decision_ms)],
      ...data.factors.map(name=>[name,row=>row.values[name]])],data.features,'NO_DATA · 因子候选等待时点证据'),
      table([['候选','factor'],['产品','symbol'],['残差 IC','pearson_residual'],['Rank IC','spearman_residual'],
        ['样本','n'],['IC 置信区间',row=>row.intervals?.ic_ci],['成本前','cost_before_mean'],
        ['成本后','cost_after_mean'],['Holm p','holm_p'],['结论','status']],tests,'DATA_BLOCKED · 暂无符合条件的留出结果')),
    panel('Beta & Risk',table([['产品','symbol'],['窗口','window'],['状态','status'],
      ['Alpha 截距','alpha_intercept'],['现货 Beta','beta_spot'],['BTC 市场 Beta','beta_btc_market'],
      ['R²','r_squared'],['残差波动','residual_volatility'],['缺失数','missing_count'],
      ['基差',row=>data.basis[row.symbol]]],data.beta)),
    panel('Paper Trading',table([['账户','name'],['虚拟本金','initial_usdt'],['现金','cash'],
      ['持仓',row=>Object.entries(row.positions).map(([symbol,size])=>symbol+' '+size)],['总敞口','gross_exposure'],
      ['净敞口','net_exposure'],['累计费','fees_total'],['Funding','funding_total'],['最大回撤','max_drawdown']],
      accounts,'NOT_STARTED · 尚无独立模拟账本'),
      table([['账户','account_id'],['UTC 决策',row=>utc(row.event_time)],['状态',row=>row.payload.status],
        ['本次成交',row=>row.payload.filled_native],['费用',row=>row.payload.fee],
        ['滑点',row=>row.payload.slippage]],data.paper.orders || []),
      table([['账户','name'],['最近净值 USDT','equity_curve']],accounts)),
  ];
}

const pages={overview,bitcoin,gold,derivatives,macro,research,warehouse,system,micro,forward,'short-horizon':shortHorizon};

async function render() {
  const ticket=++run;
  for (const stop of dispose) stop();
  dispose=[];
  const key=Object.hasOwn(pages,location.hash.slice(1))?location.hash.slice(1):'overview';
  document.querySelector('#title').textContent=titles[key];
  for (const link of document.querySelectorAll('nav a')) {
    if (link.hash==='#'+key) link.setAttribute('aria-current','page');
    else link.removeAttribute('aria-current');
  }
  toolbar.replaceChildren();
  screen.replaceChildren(notice('LOADING · 查询本机数据…'));
  try {
    const result=await pages[key]();
    if (run===ticket) screen.replaceChildren(...result);
  } catch (err) {
    if (run===ticket) screen.replaceChildren(notice('ERROR · '+err.message),button('重试',render));
  }
}

function showClock() {
  document.querySelector('#clock').textContent=utc(new Date().toISOString());
}
showClock();
setInterval(showClock,15000);
window.addEventListener('hashchange',render);
document.querySelector('#refresh').addEventListener('click',render);
document.querySelector('#logout').addEventListener('click',async () => {
  await fetch('/terminal/logout',{method:'POST'}).catch(()=>{});
  location.replace('/terminal/login');
});
render();
