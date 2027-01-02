import { budgetUsedPercent } from '../../lib/apiKeySpend';

/** The used part of a key budget. The desktop table and the mobile list use the same bar. */
export default function KeyBudgetBar({ spend, maxBudget }: { spend: number; maxBudget: number }) {
  const percent = budgetUsedPercent(spend, maxBudget);
  const color = percent > 90 ? 'bg-red-500' : percent > 70 ? 'bg-yellow-500' : 'bg-blue-500';
  return (
    <div className="h-1.5 w-full overflow-hidden rounded-full bg-gray-100">
      <div className={`h-full rounded-full ${color}`} style={{ width: `${percent}%` }} />
    </div>
  );
}
