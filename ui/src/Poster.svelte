<script lang="ts">
  let { url, title, compact = false }: { url?: string; title: string; compact?: boolean } = $props()
  let failed = $state('')
</script>

<div class:compact class="poster" aria-hidden="true">
  {#if url && failed !== url}
    <img src={url} loading="lazy" referrerpolicy="no-referrer" alt="" onerror={() => failed = url || ''} />
  {:else}
    <span>{title.trim().slice(0, 1).toLocaleUpperCase('tr')}</span>
  {/if}
</div>
