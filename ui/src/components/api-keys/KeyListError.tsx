import Button from '../Button';

/** Tells that the keys did not load, or that the page shows the last values. Reads the list again on request. */
export default function KeyListError({ error, stale, onRetry }: { error: unknown; stale: boolean; onRetry: () => void }) {
  return (
    <div role="alert" className="flex items-center justify-between gap-3 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
      <span>{stale ? 'Could not refresh the API keys. The list shows the last values.' : 'Could not load the API keys.'} {error instanceof Error ? error.message : ''}</span>
      <Button variant="secondary" size="sm" onClick={onRetry}>Retry</Button>
    </div>
  );
}
