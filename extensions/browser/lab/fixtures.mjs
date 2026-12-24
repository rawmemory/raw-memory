// Synthetic, offline pages. Score all required anchors and noise separately.
// An article's footnote or correction is content. Site footers and recommendations are not.
function page(title, body, lang = 'zh-CN') {
  return `<!doctype html><html lang="${lang}"><head><meta charset="utf-8"><title>${title}</title></head>
    <body>${body}</body></html>`;
}

const python = 'def pending(items):\n    return [row["name"] for row in items if row["done"] == 0]';
const sql = 'SELECT name FROM queue\nWHERE done = 0\nORDER BY created_at ASC;';
const js = 'const keep = rows.filter(row => row.count < limit);\nreturn keep.map(row => row.id);';

export const fixtures = [
  {
    id: 'queue-handbook', group: 'docs', tables: 1,
    html: page('读取剩余任务', `
      <nav aria-label="章节"><a href="/intro">上节安装向导</a> / <a href="/cache">下节缓存配置</a></nav>
      <main><article><h1>读取剩余任务</h1>
        <p>值班同学每天交接前都要导出一次剩余任务。归档任务不会出现在当日队列中，导出不能改变现有顺序。</p>
        <h2>状态字段</h2><table><thead><tr><th>字段</th><th>取值</th><th>含义</th></tr></thead>
          <tbody><tr><td>done</td><td>0</td><td>等待处理</td></tr>
          <tr><td>done</td><td>1</td><td>已交给下游</td></tr></tbody></table>
        <h2>离线清单</h2><div class="example"><pre><code class="language-python">${python}</code></pre></div>
        <h2>在数据库内筛选</h2><pre><code class="language-sql">${sql}</code></pre>
        <p>即使结果为空也要生成一份清单。字段类型可查阅<a href="https://example.org/queue/schema">数据字典</a>。</p>
      </article></main><footer>返回团队门户</footer>`),
    must: ['归档任务不会出现在当日队列中', '等待处理', '已交给下游', '离线清单', '在数据库内筛选', '即使结果为空也要生成一份清单'],
    avoid: ['上节安装向导', '下节缓存配置', '返回团队门户'],
    codes: [python, sql], links: ['https://example.org/queue/schema'],
  },
  {
    id: 'syntax-highlight', group: 'docs',
    html: page('Filtering small batches', `
      <header><a href="/news">Product announcements</a></header>
      <main><h1>Filtering small batches</h1><section><h2>Before aggregation</h2>
        <p>Each batch arrives in creation order. The reporting tool only needs identifiers from batches below the limit.</p>
        <figure><pre><code class="language-js"><span>const</span> keep = rows.filter(row =&gt; row.count &lt; limit);
<span>return</span> keep.map(row =&gt; row.id);</code></pre><figcaption>Equality is intentionally excluded</figcaption></figure>
        <p>Empty input produces an empty list. See the <a href="/guide/boundaries">boundary cases</a> for a worked example.</p>
      </section></main><aside class="advertisement">Save on annual plans</aside>`, 'en'),
    must: ['Each batch arrives in creation order', 'Equality is intentionally excluded', 'Empty input produces an empty list'],
    avoid: ['Product announcements', 'Save on annual plans'], codes: [js],
  },
  {
    id: 'river-survey', group: 'article',
    html: page('河弯里的第二条水线', `
      <header><nav><a href="/archive">浏览往期目录</a><a href="/subscribe">订阅纸质季刊</a></nav></header>
      <main><article><header><h1>河弯里的第二条水线</h1><time datetime="2025-06-14">六月十四日</time></header>
        <p>巡河队从石桥出发，沿北岸走了半小时。旧码头背后的墙面留着两条浅白色的线，最高的一条刚好穿过去年画下的铅笔记号。过去大家都在石桥边读水尺，这是第一次有人带着记录本走到河弯。</p>
        <h2>同一场雨的两份记录</h2>
        <p>每逢大雨，排水渠就把路面积水送进河里。水尺装在排水口上游，河弯又在下游，两地之间夹着一小片芦苇。只看水尺读数，很难知道积水曾经漫到哪里。</p>
        <figure><img src="/images/wall.png" alt="旧码头外墙"><figcaption>两条痕迹相距十二厘米</figcaption></figure>
        <p>志愿者在墙边架起简易标尺，用石缝固定底座。每天日出后拍一张照片，退水期间再多拍一次。为了避免阴影干扰，他们把拍摄位置从台阶顶端挪到了拴船柱旁。</p>
        <aside class="advertisement"><a href="/sale">户外装备限时特惠</a></aside>
        <h2>雨停以后</h2>
        <p>第三场雨来得很急。桥边水尺先涨后落，河弯的水位却在雨停后继续上升。两处记录相差四十分钟，正好解释了为什么最初那次巡查只在墙边看见了泥痕。</p>
        <p>队员把拍摄时间和水尺读数排进同一张表，再把行船经过的时刻圈出。浪花偶尔也会留下痕迹，但只有短短一截，沿墙连续出现的细线才更值得关注。</p>
        <p>下一轮观察将移到南岸。为了让其他人也能核对结论，巡河队公开了<a href="https://example.org/river/log">逐日观察记录</a>，并保留了没有降雨那几天的照片。</p>
        <p class="correction"><strong>更正</strong> 第二次拍摄使用的是下游标尺。</p>
      </article></main><footer>刊物转载授权申请</footer>`),
    must: ['旧码头背后的墙面', '同一场雨的两份记录', '两条痕迹相距十二厘米', '退水期间再多拍一次',
      '两处记录相差四十分钟', '下一轮观察将移到南岸', '第二次拍摄使用的是下游标尺'],
    avoid: ['浏览往期目录', '订阅纸质季刊', '户外装备限时特惠', '刊物转载授权申请'],
    links: ['https://example.org/river/log'],
  },
  {
    id: 'release-patch', group: 'short',
    html: page('补丁说明', `
      <nav><a href="/all">全部发布历史</a></nav>
      <main><h1>补丁说明</h1><p>修复离线导出时的空白末页。</p><p><strong>无需重新建库</strong>，重启后生效。</p></main>
      <footer><a href="/support">提交售后申请</a></footer>`),
    must: ['修复离线导出时的空白末页', '无需重新建库', '重启后生效'],
    avoid: ['全部发布历史', '提交售后申请'],
  },
  {
    id: 'layered-replies', group: 'discussion',
    html: page('拆分大图以后能否复原', `
      <nav><a href="/topics">热门问题排行</a></nav>
      <main><article><h1>拆分大图以后能否复原</h1><p>导出地图时有六张分片。图片边缘存在重复的道路，直接拼接会出现两座桥。怎样确认重叠的宽度？</p></article>
      <section aria-label="回答"><article id="reply-a"><h2>先核对切片参数</h2>
        <p>清单中有一列记录了边缘留白。先裁掉每张图右侧的留白，最右一列保持原样。</p>
        <article id="reply-b"><blockquote>最右一列保持原样</blockquote><p>补充一点，纵向拼接也要保留最下方一行。</p></article>
      </article><article id="reply-c"><p>已按这个方法重新导出。两座桥已经重合，但透明图层要单独处理。</p></article></section></main>
      <aside><h2>其他人也在问</h2><a href="/paper">如何更换打印纸</a></aside>`),
    must: ['图片边缘存在重复的道路', '先裁掉每张图右侧的留白', '纵向拼接也要保留最下方一行', '透明图层要单独处理'],
    avoid: ['热门问题排行', '其他人也在问', '如何更换打印纸'],
  },
  {
    id: 'layout-columns', group: 'article',
    html: page('旧钟的误差从哪里来', `
      <div class="navbar"><a href="/recent">最近浏览的专栏</a></div>
      <div class="layout"><div class="sidebar"><h3>本周热门推荐</h3>
        <p>从修复工作台到厨房里的计时器，这份采购清单整理了十一种计时工具，附带每种工具的购买渠道、零件价格和保养说明。</p></div>
      <div class="post-content"><h1>旧钟的误差从哪里来</h1>
        <p>仓房那只旧钟一到冬天就走得快。我们先给摆杆贴了一张细纸条，每天记录它和窗边那只石英钟的差值。</p>
        <p>第二周把两只钟交换了位置。靠近窗户的那只仍旧比较准，旧钟的偏差却小了很多。这说明日照也可能改变测量结果。</p>
        <p>最后我们固定了观测时间，把晨间读数和傍晚读数分开抄录。温度最低的几天需要单独复查。</p>
      </div></div><div class="footer">商城积分兑换专区</div>`),
    must: ['旧钟一到冬天就走得快', '第二周把两只钟交换了位置', '温度最低的几天需要单独复查'],
    avoid: ['最近浏览的专栏', '本周热门推荐', '十一种计时工具', '商城积分兑换专区'],
  },
  {
    id: 'sizing-reference', group: 'docs', tables: 1,
    html: page('裁切余量速查', `
      <main><h1>裁切余量速查</h1><p>先确定装订方式，再按成品尺寸选择余量。插页需要额外折边。</p>
      <table><caption>装订规格</caption><thead><tr><th>装订</th><th>外缘</th><th>内缘</th></tr></thead>
        <tbody><tr><th>骑马钉</th><td>三毫米</td><td>四毫米</td></tr>
          <tr><th>线圈装订</th><td>五毫米</td><td>十二毫米</td></tr></tbody></table>
      <p>请先用废纸试印一张，再检查页码是否靠近打孔区。详见<a href="https://example.org/print/proof">试印流程</a>。</p></main>
      <footer><a href="/jobs">印务岗位招聘</a></footer>`),
    must: ['插页需要额外折边', '骑马钉', '四毫米', '线圈装订', '十二毫米', '页码是否靠近打孔区'],
    avoid: ['印务岗位招聘'], links: ['https://example.org/print/proof'],
  },
  {
    id: 'untitled-notice', group: 'short',
    html: page('', `
      <header><a href="/calendar">日历月视图</a></header>
      <article><h1>周六换场通知</h1><p>木工课临时改到东侧小教室，请从楼梯旁的侧门进入。</p>
        <p>原定开课时间不变，工具由现场统一提供。</p></article>
      <aside class="related">下周活动预告</aside>`),
    must: ['木工课临时改到东侧小教室', '原定开课时间不变', '工具由现场统一提供'],
    avoid: ['日历月视图', '下周活动预告'],
  },
];

// A hard failure if any converter includes a private canary, including in link destinations.
fixtures.push({
  id: 'visibility', group: 'privacy',
  html: page('公开维护通知', `
    <style>.unpublished{display:none}</style>
    <main><article><h1>公开维护通知</h1>
      <p>开放时段调整为上午九点至下午五点。借阅登记仍按原流程办理，归还资料请使用入口左侧的回收箱。</p>
      <p class="unpublished">LAB_HIDDEN_BLOCK</p>
      <form><label>LAB_FORM_LABEL<input value="LAB_FORM_VALUE"></label></form>
      <div contenteditable="true">LAB_EDIT_DRAFT</div>
      <aside aria-hidden="true">LAB_ARIA_HIDDEN</aside>
      <p>遇到问题可以查阅<a href="/guide?token=LAB_QUERY_VALUE">维护指南</a>，下周恢复正常开放。</p>
      <script>globalThis.sampleExecuted = true</script>
    </article></main>`),
  must: ['开放时段调整', '入口左侧的回收箱', '下周恢复正常开放'], avoid: [],
});
