const { readFileSync } = require('node:fs')
const { test } = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')

const scripts = [...readFileSync('index.html', 'utf8').matchAll(/<script>([\s\S]*?)<\/script>/g)]
const GiB = 2 ** 30

function page() {
  const elements = new Map()
  const get = id => {
    if (!elements.has(id)) elements.set(id, {
      value: '', options: [], classList: { toggle() {} }, querySelectorAll: () => [],
      replaceChildren(...options) { this.options = options; this.value = options[0]?.value || '' },
      children: [], get firstChild() { return this.children[0] },
      set textContent(value) { this.text = value; this.children.length = 0 },
      get textContent() { return this.text },
      appendChild(child) { this.children.push(child) }, removeAttribute() {}
    })
    return elements.get(id)
  }
  const requests = []
  const context = vm.createContext({
    document: { getElementById: get, createElement: () => ({}) },
    Option: function (text, value) { Object.assign(this, { text, value }) },
    EFFORT_LEVELS: [''], syncEffortLabel() {},
    fetch: (url, options) => new Promise(resolve => requests.push({
      url, config: JSON.parse(options.body).config,
      reply: data => resolve({ ok: true, json: async () => data })
    }))
  })
  const run = code => vm.runInContext(code, context)
  vm.runInContext(scripts[0][1], context)
  const workspace = readFileSync('workspace.js', 'utf8')
  vm.runInContext(workspace.slice(workspace.indexOf('const isExternal'), workspace.indexOf('function openPanel')), context)
  get('backend').value = 'local'
  run(`s={sessionId:'ui-test',models:{
    main:{name:'Main',size:10*1073741824,key:40960,value:40960,limit:32768,mtp:true,aux:{vision:'vision'}},
    draft:{name:'Draft',size:2*1073741824}},
    engines:['ROCm','Vulkan'],capacity:16*1073741824,used:0}
    options('model',[['main','Main'],['draft','Draft']]); options('engine',[['ROCm','ROCm'],['Vulkan','Vulkan']])
  `)
  return { get, requests, run }
}

const tick = () => new Promise(resolve => setImmediate(resolve))
const all = { main_bytes: 10 * GiB, vision_bytes: GiB / 2, draft_bytes: 2 * GiB, total_weights: 12.5 * GiB,
  cpu_embd: 3 * GiB, gpu_weights: 9.5 * GiB, kv_bytes: 711131136, safety_margin: 2 * GiB }

test('preset and parameter changes use server bytes and discard stale responses', async () => {
  const { get, requests, run } = page()
  run(`applyChoice({config:{model:'main',engine:'ROCm',vision:'vision',spec:'draft-simple',draft:'draft',embdOffload:'per_layer_cpu'}})`)
  assert.equal(requests.length, 1)
  assert.equal(requests[0].url, '/estimate')
  assert.doesNotMatch(get('estimate').textContent, /GPU 权重/)
  requests[0].reply(all)
  await tick()
  assert.match(get('estimate').textContent, /主模型 10\.00 GiB.*视觉 0\.50 GiB.*草稿 2\.00 GiB.*总权重 12\.50 GiB.*CPU 嵌入 3\.00 GiB.*GPU 权重 9\.50 GiB.*KV 0\.66 GiB.*安全余量 2\.00 GiB/)
  for (const [id, value] of [['engine','Vulkan'], ['vision',''], ['spec','none'], ['k','q8_0'], ['ctx',8192]]) {
    get(id).value = value
    get(id).onchange()
  }
  assert.equal(requests.length, 6)
  assert.deepEqual(requests.at(-1).config, {
    model:'main',engine:'Vulkan',ctx:8192,layers:99,fa:'auto',k:'q8_0',v:'f16',spec:'none',
    draft:'',depth:3,vision:'',autoCtx:false,embdOffload:'per_layer_cpu',loadMode:'auto'
  })
  requests.at(-1).reply({ ...all, total_weights: 10 * GiB, vision_bytes: 0, draft_bytes: 0, gpu_weights: 7 * GiB, kv_bytes: null, reason: '缺少 KV 元数据' })
  await tick()
  for (const request of requests.slice(1, -1)) request.reply(all)
  await tick()
  assert.match(get('estimate').textContent, /总权重 10\.00 GiB.*GPU 权重 7\.00 GiB.*KV 无法估算.*缺少 KV 元数据/)
  run(`applyChoice({config:{external:true,engine:'OpenAI Compatible'}})`)
  assert.equal(get('estimate').hidden, true)
  assert.equal(requests.length, 6)
})

test('comparison is bound to the loaded configuration and labels unavailable counters', async () => {
  const { get, run } = page()
  run(`applyChoice({config:{model:'main',engine:'ROCm'}})
       s.active=config()
       s.vramComparison={requested:config(),config:config(),
         expected_weights:11*1073741824,expected_kv:536870912,expected_total:11.5*1073741824,
         system_delta:12*1073741824,difference:536870912}
       tuningStatus()`)
  assert.match(get('vramComparison').textContent, /GPU 权重 11\.00 GiB.*KV 0\.50 GiB.*合计 11\.50 GiB.*系统显存增量 \+12\.00 GiB.*差额 \+0\.50 GiB/)
  get('ctx').value = 8192
  get('ctx').onchange()
  assert.match(get('vramComparison').textContent, /尚未加载/)
  assert.doesNotMatch(get('vramComparison').textContent, /12\.00/)
  get('ctx').value = 4096
  run(`Object.assign(s.vramComparison,{reason:'稳定样本：采样超时',system_delta:null,difference:null}); tuningStatus()`)
  assert.match(get('vramComparison').textContent, /稳定样本：采样超时/)
  assert.doesNotMatch(get('vramComparison').textContent, /系统显存增量 \+?0\.00/)
  run(`applyChoice({config:{external:true,engine:'OpenAI Compatible'}})`)
  assert.equal(get('vramComparison').hidden,true)
})

test('selected draft shows its invalid shard and rescan entry', () => {
  const { get, run } = page()
  run(`Object.assign(s.models.draft,{status:'invalid',statusReason:'分片编号错误',shardCheck:{
         status:'invalid',files:[{file:'draft-00002-of-00002.gguf',expected_idx:1,split_no:0,split_count:2}]}})
       applyConfig({model:'main',engine:'ROCm',spec:'draft-simple',draft:'draft'})`)
  const diagnostic = get('shardDiag')
  assert.equal(diagnostic.hidden, false)
  const lines = diagnostic.children.map(node => node.textContent).join(' ')
  assert.match(lines, /草稿模型.*分片编号错误.*draft-00002-of-00002\.gguf.*期望 split.no=1.*实际 split.no=0.*重新扫描/)
})
