<script lang="ts">
  import { onMount, tick } from 'svelte'
  import Poster from './Poster.svelte'

  type Section = 'discover' | 'library' | 'recent' | 'live' | 'downloads' | 'settings' | 'status'
  type Kind = 'movie' | 'series' | 'channel' | 'episode'
  type Item = {
    key: string; kind: Kind; name: string; original_name?: string; artwork?: string;
    selected: boolean; download: boolean; active: boolean; groups?: string[];
    year?: number; rating?: number; quality?: string; summary?: string; cast?: string;
    trailer?: string; added?: number; first_seen?: number; episode?: number; season?: number;
    duration?: number; checked?: number; episodes?: Item[]; generated?: number; local?: number
  }
  type Recent = {title: Item; date: number | null; season: number | null; episodes: Item[]; episode_count?: number}
  type Page<T> = {items: T[]; total: number; page: number; size: number}
  type Group = {name: string; total: number}
  type Category = {name: string; total: number; selected: number; visible: boolean}
  type CategoryKind = 'movie' | 'series' | 'channel'
  type Guide = {name: string; start: number; stop?: number}
  type Status = {
    configured: boolean; ok: boolean; problems: string[]; events: {time: number; message: string}[];
    last_catalog?: number; last_full_sweep?: number; last_sync?: number; epg_error?: string; indexed_series: number; total_series: number;
    pending_series: number; epg_channels: number; provider_jobs: string[]; automatic_refresh: boolean;
    account: {expires?: number; active_connections?: number; max_connections?: number}
  }
  type Downloads = {
    enabled: boolean; state: string; queue: string[];
    history: {name: string; result: string; time: number}[];
    current?: {name: string; downloaded: number; total: number}
  }

  const navigation: {id: Section; label: string; icon: string}[] = [
    {id: 'discover', label: 'Arama', icon: '⌕'},
    {id: 'library', label: 'Kütüphanem', icon: '▤'},
    {id: 'recent', label: 'Son Eklenenler', icon: '◷'},
    {id: 'live', label: 'Canlı TV', icon: '▣'},
    {id: 'downloads', label: 'İndirmeler', icon: '↓'},
    {id: 'settings', label: 'Ayarlar', icon: '⚙'},
    {id: 'status', label: 'Durum', icon: '◎'}
  ]
  const categoryKinds: {id: CategoryKind; label: string; unit: string}[] = [
    {id: 'movie', label: 'Film', unit: 'film'},
    {id: 'series', label: 'Dizi', unit: 'dizi'},
    {id: 'channel', label: 'Canlı TV', unit: 'kanal'}
  ]
  const kinds = {movie: 'Film', series: 'Dizi', channel: 'Kanal', episode: 'Bölüm'}
  const dateFormat = new Intl.DateTimeFormat('tr', {dateStyle: 'medium', timeStyle: 'short'})
  const hourFormat = new Intl.DateTimeFormat('tr', {hour: '2-digit', minute: '2-digit'})
  const formatter = new Intl.NumberFormat('tr')
  let section = $state<Section>('recent')
  let query = $state('')
  let kind = $state('')
  let group = $state('')
  let year = $state('')
  let rating = $state('')
  let quality = $state('')
  let selectedOnly = $state(false)
  let undated = $state(false)
  let page = $state(1)
  let total = $state(0)
  let pageSize = $state(24)
  let groups = $state<Group[]>([])
  let items = $state<Item[]>([])
  let recent = $state<Recent[]>([])
  let status = $state<Status | null>(null)
  let downloads = $state<Downloads | null>(null)
  let detail = $state<Item | null>(null)
  let guide = $state<Guide[]>([])
  let categoryKind = $state<CategoryKind>('movie')
  let categories = $state<Category[]>([])
  let categoryQuery = $state('')
  let dialog: HTMLDialogElement
  let error = $state('')
  let message = $state('')
  let loading = $state(false)
  let working = $state('')
  let confirmCleanup = $state(false)
  let generation = 0
  let searchTimer: ReturnType<typeof setTimeout>

  const heading = $derived(navigation.find(item => item.id === section)?.label || '')
  const lastPage = $derived(Math.max(1, Math.ceil(total / pageSize)))
  const fold = (value: string) => value.replace(/[İIı]/g, 'i').toLowerCase()
  const listedCategories = $derived(categories.filter(item => fold(item.name).includes(fold(categoryQuery.trim()))))
  const shownCategories = $derived(categories.filter(item => item.visible))
  const categoryUnit = $derived(categoryKinds.find(item => item.id === categoryKind)?.unit || '')
  const sections = $derived(
    Array.from(new Set(detail?.episodes?.map(episode => episode.season) || []))
  )

  function date(value?: number | null) {
    return value ? dateFormat.format(value * 1000) : '—'
  }

  function queryString(values: Record<string, string | number | boolean | undefined>) {
    const params = new URLSearchParams()
    for (const [key, value] of Object.entries(values)) {
      if (value !== undefined && value !== '' && value !== false) params.set(key, String(value))
    }
    return params.toString()
  }

  async function api<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
    const response = await fetch(path, {
      method,
      headers: body ? {'Content-Type': 'application/json'} : undefined,
      body: body ? JSON.stringify(body) : undefined
    })
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}))
      throw new Error(typeof payload.detail === 'string' ? payload.detail : 'İstek tamamlanamadı.')
    }
    return response.json()
  }

  async function checkStatus() {
    const previous = status
    try {
      status = await api<Status>('/api/status')
      if (previous && (previous.last_catalog !== status.last_catalog ||
          previous.provider_jobs.length > status.provider_jobs.length ||
          (section === 'library' && previous.last_sync !== status.last_sync))) {
        await load()
        if (detail && detail.kind !== 'channel' && dialog?.open) {
          detail = await api<Item>(`/api/titles/${detail.key}`)
        }
      } else if (section === 'downloads') {
        downloads = await api<Downloads>('/api/downloads')
      }
    } catch {
      // An explicit action surfaces the error. Polling keeps the last visible data.
    }
  }

  async function load() {
    const current = ++generation
    loading = true
    error = ''
    try {
      if (section === 'status') {
        status = await api<Status>('/api/status')
        return
      }
      if (section === 'downloads') {
        downloads = await api<Downloads>('/api/downloads')
        return
      }
      if (section === 'settings') {
        const target = categoryKind
        const result = await api<Category[]>(`/api/settings/categories/${target}`)
        if (current === generation && target === categoryKind) categories = result
        return
      }
      const params = {page, size: 24}
      if (section === 'recent') {
        const data = await api<Page<Recent>>(`/api/recent?${queryString({...params, undated})}`)
        if (current === generation) {
          recent = data.items
          total = data.total
          pageSize = data.size
        }
        return
      }
      if (section === 'discover' && !query.trim()) {
        items = []
        total = 0
        return
      }
      const path = section === 'discover' ? '/api/catalog' : section === 'library' ? '/api/library' : '/api/live/channels'
      const filters = section === 'discover' ? {kind, year, rating, quality, group, selected: selectedOnly} :
        section === 'live' ? {group, selected: selectedOnly} : {}
      const data = await api<Page<Item>>(`${path}?${queryString({...params, ...filters, q: query})}`)
      if (current === generation) {
        items = data.items
        total = data.total
        pageSize = data.size
      }
    } catch (cause) {
      if (current === generation) error = (cause as Error).message
    } finally {
      if (current === generation) loading = false
    }
  }

  async function loadGroups() {
    const channel = section === 'live'
    if (section !== 'discover' && !channel) return
    const target = channel ? 'channel' : kind
    try {
      const result = await api<Group[]>(`/api/categories?${queryString({kind: target})}`)
      if ((!channel && section === 'discover' && target === kind) || (channel && section === 'live')) groups = result
    } catch {
      groups = []
    }
  }

  function navigate(id: Section, updateHash = true) {
    if (updateHash && location.hash !== `#${id}`) history.pushState(null, '', `#${id}`)
    clearTimeout(searchTimer)
    section = id
    query = ''
    kind = ''
    group = ''
    year = ''
    rating = ''
    quality = ''
    selectedOnly = false
    undated = false
    categoryQuery = ''
    categories = []
    page = 1
    groups = []
    items = []
    recent = []
    total = 0
    message = ''
    void load()
    void loadGroups()
    window.scrollTo({top: 0})
  }

  function pickCategoryKind(id: CategoryKind) {
    categoryKind = id
    categories = []
    message = ''
    void load()
  }

  async function showCategories(names: string[], visible: boolean) {
    if (!names.length) return
    const target = categoryKind
    working = 'categories'
    error = ''
    message = ''
    try {
      const result = await api<Category[]>(`/api/settings/categories/${target}`, 'PUT',
        {categories: Object.fromEntries(names.map(name => [name, visible]))})
      if (target === categoryKind) categories = result
      message = names.length === 1 ? `${names[0]} ${visible ? 'gösteriliyor' : 'gizlendi'}.` :
        `${names.length} kategori ${visible ? 'gösteriliyor' : 'gizlendi'}.`
    } catch (cause) {
      error = (cause as Error).message
      await load()
    } finally {
      working = ''
    }
  }

  function pickFilters() {
    page = 1
    void load()
  }

  function search() {
    clearTimeout(searchTimer)
    searchTimer = setTimeout(pickFilters, 180)
  }

  function turnPage(value: number) {
    page = value
    void load()
    window.scrollTo({top: 0, behavior: 'smooth'})
  }

  function keyId(item: Item) {
    return item.key.split(':')[1]
  }

  async function showDetail(item: Item) {
    error = ''
    confirmCleanup = false
    guide = []
    detail = item
    await tick()
    if (!dialog.open) dialog.showModal()
    try {
      if (item.kind === 'channel') {
        const result = await api<Guide[]>(`/api/live/channels/${keyId(item)}/guide`)
        if (detail?.key === item.key) guide = result
      } else {
        const result = await api<Item>(`/api/titles/${item.key}`)
        if (detail?.key === item.key) detail = {...item, ...result}
      }
    } catch (cause) {
      error = (cause as Error).message
    }
  }

  async function choose(item: Item, selected: boolean, download = item.download) {
    const endpoint = item.kind === 'channel' ? `/api/live/channels/${keyId(item)}/selection` :
      `/api/titles/${item.key}/selection`
    working = item.key
    error = ''
    try {
      const result = await api<{selected: boolean; download?: boolean}>(endpoint, 'PUT', {selected, download})
      if (detail?.key === item.key) detail = {...detail, selected: result.selected, download: Boolean(result.download)}
      message = result.selected ? 'Seçim kaydedildi.' : 'Seçim kaldırıldı.'
      await load()
    } catch (cause) {
      error = (cause as Error).message
    } finally {
      working = ''
    }
  }

  async function action(path: string, label: string, method = 'POST') {
    working = path
    error = ''
    try {
      await api(path, method)
      message = label
      await checkStatus()
      return true
    } catch (cause) {
      error = (cause as Error).message
      return false
    } finally {
      working = ''
    }
  }

  onMount(() => {
    const fromHash = () => {
      const id = location.hash.slice(1)
      navigate(navigation.find(item => item.id === id)?.id || 'recent', false)
    }
    fromHash()
    void checkStatus()
    window.addEventListener('hashchange', fromHash)
    const polling = setInterval(() => void checkStatus(), 5000)
    return () => {
      window.removeEventListener('hashchange', fromHash)
      clearInterval(polling)
      clearTimeout(searchTimer)
    }
  })
</script>

{#snippet card(item: Item)}
  <article class="media-card">
    <button class="card-open" onclick={() => showDetail(item)} aria-label={item.name}>
      <Poster url={item.artwork} title={item.name} compact={item.kind === 'channel'} />
      <div class="card-info">
        <div class="card-meta">{kinds[item.kind]}{item.year ? ` · ${item.year}` : ''}</div>
        <h2>{item.name}</h2>
        {#if item.groups?.length}<div class="card-group" title={item.groups.join(', ')}>{item.groups.join(' · ')}</div>{/if}
        {#if item.quality || item.rating}
          <p class="card-meta">{[item.quality, item.rating ? `★ ${item.rating}` : ''].filter(Boolean).join(' · ')}</p>
        {/if}
      </div>
    </button>
    <div class="card-actions">
      <button class:chosen={item.selected} class="quiet" disabled={working === item.key || (!item.active && !item.selected)}
        aria-pressed={item.selected} onclick={() => choose(item, !item.selected)}>
        {item.selected ? '✓ Seçili' : '+ Ekle'}
      </button>
      {#if section === 'library' && item.kind !== 'channel'}
        <small>{item.generated || 0} STRM · {item.local || 0} yerel</small>
      {/if}
    </div>
  </article>
{/snippet}

<a class="skip" href="#main">İçeriğe geç</a>
<div class="shell">
  <aside class="rail">
    <a class="brand" href="#recent" onclick={(event) => { event.preventDefault(); navigate('recent') }}>
      <span class="brand-icon" aria-hidden="true">m</span><span>m3u<span class="brand-accent">2</span>strm</span>
    </a>
    <nav aria-label="Ana menü">
      {#each navigation as item}
        <a href={'#' + item.id} class:active={section === item.id} aria-current={section === item.id ? 'page' : undefined}
          onclick={(event) => { event.preventDefault(); navigate(item.id) }}>
          <span class="nav-icon" aria-hidden="true">{item.icon}</span><span>{item.label}</span>
        </a>
      {/each}
    </nav>
    <div class="rail-foot">
      <span class:notice={!status?.last_catalog} class="indicator" aria-hidden="true"></span>
      <span>{status?.last_catalog ? 'Xtream kataloğu' : 'Katalog bekleniyor'}</span>
    </div>
  </aside>

  <main id="main">
    <header class="headline">
      <div><h1>{heading}</h1>
        {#if ['discover', 'library', 'recent', 'live'].includes(section) && !loading && (section !== 'discover' || query.trim())}
          <p>{formatter.format(total)} {section === 'live' ? 'kanal' : section === 'recent' ? 'kayıt' : 'başlık'}</p>
        {/if}
      </div>
      {#if section === 'status'}
        <button class="primary" disabled={!status?.configured || status?.provider_jobs.includes('refresh') || Boolean(working)}
          onclick={() => action('/api/catalog/refresh', 'Xtream yenilemesi sıraya alındı.')}>
          <span aria-hidden="true">↻</span> {status?.provider_jobs.includes('refresh') ? 'Yenileniyor…' : 'Kataloğu yenile'}
        </button>
      {/if}
    </header>

    {#if error}<p class="feedback problem" role="alert">{error}</p>{/if}
    {#if message}<p class="feedback" role="status">{message}</p>{/if}

    {#if section === 'discover' || section === 'library' || section === 'live'}
      <div class="filters">
        <label class="search"><span aria-hidden="true">⌕</span><input type="search" aria-label="Başlık ara"
          placeholder={section === 'live' ? 'Kanal ara' : 'Başlık ara'} bind:value={query} oninput={search} /></label>
        {#if section === 'discover'}
          <select aria-label="İçerik türü" bind:value={kind} onchange={() => { group = ''; pickFilters(); void loadGroups() }}>
            <option value="">Film ve dizi</option><option value="movie">Film</option><option value="series">Dizi</option>
          </select>
        {/if}
        {#if section !== 'library'}
          <select aria-label="Kategori" bind:value={group} onchange={pickFilters}>
            <option value="">Tüm kategoriler</option>
            {#each groups as category}<option value={category.name}>{category.name} ({category.total})</option>{/each}
          </select>
          <label class="toggle"><input type="checkbox" bind:checked={selectedOnly} onchange={pickFilters} /> Seçililer</label>
        {/if}
        {#if section === 'discover'}
          <input class="year" aria-label="Yıl" type="text" inputmode="numeric" maxlength="4" placeholder="Yıl"
            bind:value={year} onchange={() => { if (year && !/^(19|20)\d{2}$/.test(year)) year = ''; pickFilters() }} />
          <select aria-label="En düşük puan" bind:value={rating} onchange={pickFilters}>
            <option value="">Puan</option><option value="6">6+</option><option value="7">7+</option><option value="8">8+</option>
          </select>
          <select aria-label="Görüntü kalitesi" bind:value={quality} onchange={pickFilters}>
            <option value="">Kalite</option><option>4K</option><option>1080p</option><option>720p</option><option>SD</option>
          </select>
        {/if}
      </div>
      {#if section === 'discover' && !query.trim()}
        <p class="empty">Aramak için bir film veya dizi adı yaz.</p>
      {:else if loading && !items.length}
        <p class="empty" role="status">Yükleniyor…</p>
      {:else if !items.length}
        <div class="empty">
          <h2>{section === 'discover' && !status?.last_catalog ? 'Katalog henüz alınmadı' : 'Kayıt bulunamadı'}</h2>
          {#if section === 'discover' && status && !status.last_catalog}
            <p>{status.configured ? 'Hazır olduğunda Kataloğu yenile düğmesiyle başla.' : 'Başlamak için Xtream bağlantı ayarlarını gir.'}</p>
          {/if}
        </div>
      {:else}
        {#if section === 'library' && items.some(item => !item.selected)}
          {#if items.some(item => item.selected)}
            <div class="media-grid">{#each items.filter(item => item.selected) as item (item.key)}{@render card(item)}{/each}</div>
          {/if}
          <h2 class="list-heading">Diskte kalanlar</h2>
          <div class="media-grid">{#each items.filter(item => !item.selected) as item (item.key)}{@render card(item)}{/each}</div>
        {:else}
          <div class="media-grid" class:channels={section === 'live'}>
            {#each items as item (item.key)}{@render card(item)}{/each}
          </div>
        {/if}
      {/if}
    {:else if section === 'recent'}
      <div class="tabs" aria-label="Eklenme tarihi">
        <button class:chosen={!undated} aria-pressed={!undated} onclick={() => { undated = false; pickFilters() }}>Son eklenenler</button>
        <button class:chosen={undated} aria-pressed={undated} onclick={() => { undated = true; pickFilters() }}>Tarihi bilinmiyor</button>
      </div>
      {#if status && (status.indexed_series < status.total_series || status.pending_series > 0)}
        <p class="feedback">Dizi taraması sürüyor · {status.indexed_series} / {status.total_series} dizi</p>
      {/if}
      <div class="timeline">
        {#each recent as entry (`${entry.title.key}-${entry.season}`)}
          <article class="timeline-row">
            <Poster compact url={entry.title.artwork} title={entry.title.name} />
            <div>
              <div class="card-meta">{entry.date ? date(entry.date) : 'Tarih bilinmiyor'} · {kinds[entry.title.kind]}
                {#if entry.date && (entry.season === null ? !entry.title.added : !entry.episodes.find(item => item.added === entry.date))}
                  · İlk görüldü
                {/if}
              </div>
              <button class="text-button" onclick={() => showDetail(entry.title)}>{entry.title.name}</button>
              {#if entry.season !== null}
                <p>{entry.season}. sezon · {entry.episode_count || entry.episodes.length} bölüm</p>
                <div class="chips">
                  {#each entry.episodes as episode (episode.key)}
                    <span title={`${episode.name} · ${date(episode.added || episode.first_seen)}`}>B{episode.episode}</span>
                  {/each}
                </div>
              {/if}
            </div>
            <button class:chosen={entry.title.selected} class="quiet" aria-pressed={entry.title.selected}
              disabled={working === entry.title.key} onclick={() => choose(entry.title, !entry.title.selected)}>
              {entry.title.selected ? '✓ Seçili' : '+ Ekle'}
            </button>
          </article>
        {:else}
          <p class="empty">{loading ? 'Yükleniyor…' : 'Bu görünümde kayıt yok.'}</p>
        {/each}
      </div>
    {:else if section === 'downloads' && downloads}
      <div class="status-grid">
        <section class="panel"><h2>İndirme durumu</h2><p>{downloads.enabled ? downloads.state : 'İndirici kapalı'}</p>
          {#if downloads.current}
            <p>{downloads.current.name}</p>
            {#if downloads.current.total}
              <progress max={downloads.current.total} value={downloads.current.downloaded} aria-label="İndirme ilerlemesi"></progress>
            {:else}
              <progress aria-label="İndirme devam ediyor"></progress>
            {/if}
          {/if}
        </section>
        <section class="panel"><h2>Kuyruk</h2>
          {#if downloads.queue.length}<ol>{#each downloads.queue as name}<li>{name}</li>{/each}</ol>{:else}<p>Kuyruk boş.</p>{/if}
        </section>
        <section class="panel wide"><h2>Geçmiş</h2>
          {#each downloads.history as row}<p>{row.name} · {row.result} · {date(row.time)}</p>{:else}<p>İndirme kaydı yok.</p>{/each}
        </section>
      </div>
    {:else if section === 'settings'}
      <h2 class="section-title">Kategoriler</h2>
      <p class="hint">Yalnız işaretli kategoriler Arama, Son Eklenenler ve Canlı TV sayfalarında görünür.
        Gizlediğin bir kategoriden daha önce seçtiğin başlıklar kütüphanende kalır.</p>
      <div class="tabs" aria-label="İçerik türü">
        {#each categoryKinds as option}
          <button class:chosen={categoryKind === option.id} aria-pressed={categoryKind === option.id}
            onclick={() => pickCategoryKind(option.id)}>{option.label}</button>
        {/each}
      </div>
      <div class="filters">
        <label class="search"><span aria-hidden="true">⌕</span><input type="search" aria-label="Kategori ara"
          placeholder="Kategori ara" bind:value={categoryQuery} /></label>
        <button disabled={Boolean(working) || !listedCategories.some(item => !item.visible)}
          onclick={() => showCategories(listedCategories.filter(item => !item.visible).map(item => item.name), true)}>
          Listelenenleri göster</button>
        <button disabled={Boolean(working) || !listedCategories.some(item => item.visible)}
          onclick={() => showCategories(listedCategories.filter(item => item.visible).map(item => item.name), false)}>
          Listelenenleri gizle</button>
      </div>
      {#if categories.length}
        <p class="hint">{shownCategories.length} / {categories.length} kategori açık ·
          {formatter.format(shownCategories.reduce((sum, item) => sum + item.total, 0))} {categoryUnit} görünüyor</p>
        <ul class="categories">
          {#each listedCategories as category (category.name)}
            <li><label class:off={!category.visible}>
              <input type="checkbox" checked={category.visible} disabled={Boolean(working)}
                onchange={(event) => showCategories([category.name], event.currentTarget.checked)} />
              <span class="category-name">{category.name}</span>
              <small>{formatter.format(category.total)} {categoryUnit}{category.selected ? ` · ${category.selected} seçili` : ''}</small>
            </label></li>
          {:else}
            <li class="empty">Bu adla kategori yok.</li>
          {/each}
        </ul>
      {:else}
        <p class="empty" role="status">{loading ? 'Yükleniyor…' : 'Kategoriler katalog yenilenince görünür.'}</p>
      {/if}
    {:else if section === 'status' && status}
      <div class="status-grid">
        <section class="panel">
          <h2>Xtream</h2>
          <dl>
            <dt>Son katalog yenilemesi</dt><dd>{date(status.last_catalog)}</dd>
            <dt>Son tam bölüm taraması</dt><dd>{date(status.last_full_sweep)}</dd>
            <dt>Dizi taraması</dt><dd>{status.indexed_series} / {status.total_series}</dd>
            <dt>Yeniden taranacak dizi</dt><dd>{status.pending_series}</dd>
            <dt>Abonelik bitişi</dt><dd>{date(status.account.expires)}</dd>
            <dt>Zamanlı yenileme</dt><dd>{status.automatic_refresh ? 'Açık' : 'Kapalı'}</dd>
          </dl>
        </section>
        <section class="panel">
          <h2>Dosyalar ve rehber</h2>
          <dl><dt>Son yerel senkron</dt><dd>{date(status.last_sync)}</dd>
            <dt>Rehberli kanal</dt><dd>{status.epg_channels}</dd>
            {#if status.epg_error}<dt>Xtream rehberi</dt><dd>Sağlayıcı sunmuyor veya okunamadı</dd>{/if}</dl>
          <button class="quiet" disabled={Boolean(working)} onclick={() => action('/api/sync', 'Yerel senkron sıraya alındı.')}>↻ Dosyaları eşitle</button>
        </section>
        {#if status.problems.length}
          <section class="panel wide"><h2>Durum uyarıları</h2>
            <ul>{#each status.problems as problem}<li>{problem}</li>{/each}</ul>
          </section>
        {/if}
        <section class="panel wide"><h2>Son işlemler</h2>
          {#each status.events as event}<p><time>{date(event.time)}</time> · {event.message}</p>{:else}<p>Henüz işlem kaydı yok.</p>{/each}
        </section>
      </div>
    {:else if loading}
      <p class="empty" role="status">Yükleniyor…</p>
    {/if}

    {#if ['discover', 'library', 'recent', 'live'].includes(section) && lastPage > 1}
      <nav class="pagination" aria-label="Sayfalama">
        <button disabled={page <= 1 || loading} onclick={() => turnPage(page - 1)}>← Önceki</button>
        <span>{page} / {lastPage}</span>
        <button disabled={page >= lastPage || loading} onclick={() => turnPage(page + 1)}>Sonraki →</button>
      </nav>
    {/if}
  </main>
</div>

<dialog bind:this={dialog} aria-labelledby="detail-title">
  {#if detail}
    {@const item = detail}
    <div class="dialog-top">
      <span>{kinds[item.kind]}</span>
      <form method="dialog"><button aria-label="Detayı kapat">×</button></form>
    </div>
    <div class="detail-intro">
      <Poster url={item.artwork} title={item.name} compact={item.kind === 'channel'} />
      <div>
        <h2 id="detail-title">{item.name}</h2>
        {#if item.original_name && item.original_name !== item.name}<p>{item.original_name}</p>{/if}
        <p>{[...(item.groups || []), item.year, item.quality].filter(Boolean).join(' · ')}</p>
        {#if item.summary}<p>{item.summary}</p>{/if}
        {#if item.cast}<p>Oyuncular · {item.cast}</p>{/if}
        {#if item.trailer}<a href={`https://www.youtube.com/watch?v=${item.trailer}`} target="_blank" rel="noreferrer">Fragmanı aç ↗</a>{/if}
      </div>
    </div>
    {#if error}<p class="feedback problem" role="alert">{error}</p>{/if}
    <div class="detail-actions">
      <button class="primary" disabled={working === item.key || (!item.active && !item.selected)}
        onclick={() => choose(item, !item.selected)}>{item.selected ? 'Seçimi kaldır' : item.kind === 'channel' ? 'Kanalı ekle' : 'Kütüphaneye ekle'}</button>
      {#if item.kind !== 'channel'}
        <button aria-pressed={item.download} disabled={working === item.key || !item.active}
          onclick={() => choose(item, true, !item.download)}>{item.download ? '✓ İndirme seçili' : '↓ İndirmeyi seç'}</button>
        {#if !item.checked && item.active}
          <button disabled={Boolean(working) || status?.provider_jobs.includes(item.key)}
            onclick={() => action(`/api/titles/${item.key}/refresh`, 'Detay güncellemesi sıraya alındı.')}>Detayı yenile</button>
        {/if}
        {#if item.generated && !item.selected}
          {#if confirmCleanup}
            <button disabled={Boolean(working)} onclick={async () => {
              if (await action(`/api/library/${item.key}/files`, 'Uygulamanın ürettiği dosyalar temizlendi.', 'DELETE')) {
                dialog.close(); await load()
              }
            }}>Temizlemeyi onayla</button>
          {:else}
            <button onclick={() => confirmCleanup = true}>Üretilen dosyaları temizle</button>
          {/if}
        {/if}
      {/if}
    </div>
    {#if item.kind === 'series' && sections.length}
      {#each sections as season}
        <details open={season === sections[0]}>
          <summary>{season}. sezon</summary>
          <ul class="episodes">
            {#each (item.episodes || []).filter(episode => episode.season === season) as episode (episode.key)}
              <li><strong>B{episode.episode}</strong> {episode.name}
                <small>{[episode.quality, episode.duration ? `${Math.round(episode.duration / 60)} dk` : '',
                  episode.added || episode.first_seen ? date(episode.added || episode.first_seen) : ''].filter(Boolean).join(' · ')}</small></li>
            {/each}
          </ul>
        </details>
      {/each}
    {:else if item.kind === 'channel'}
      <section class="guide">
        <h3>Program rehberi</h3>
        {#each guide as program}
          <p><time>{hourFormat.format(program.start * 1000)}</time> {program.name}</p>
        {:else}<p>Bu kanal için program verisi yok.</p>{/each}
      </section>
    {/if}
  {/if}
</dialog>
