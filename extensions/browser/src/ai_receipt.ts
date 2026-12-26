/** Aggregate receipts contain no message identities or per-row storage state. */
export function validReceipt(value:unknown, expected:number): value is {accepted:number; filtered:number} {
  if (!value || typeof value!=='object' || !('accepted' in value) || !('filtered' in value)) return false;
  return value.accepted === expected && typeof value.filtered==='number' &&
    Number.isInteger(value.filtered) && value.filtered>=0 && value.filtered<=expected;
}
