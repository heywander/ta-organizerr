<script lang="ts">
    export let icon = "bi-inbox";
</script>

<div class="empty-state">
    <i class={`bi ${icon}`} aria-hidden="true"></i>
    <span><slot /></span>
</div>
