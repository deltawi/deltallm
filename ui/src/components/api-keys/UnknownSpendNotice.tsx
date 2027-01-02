import Button from '../Button';

/** Tells how many keys have no spend value, and reads the list again on request. */
export default function UnknownSpendNotice({ count, onRetry }: { count: number; onRetry: () => void }) {
  return (
    <div role="status" className="flex items-center justify-between gap-3 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
      <span>The gateway cannot read the spend of {count} {count === 1 ? 'key' : 'keys'} on this page now.</span>
      <Button variant="secondary" size="sm" onClick={onRetry}>Retry</Button>
    </div>
  );
}
