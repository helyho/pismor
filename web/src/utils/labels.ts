// 记忆状态与形态的中文标签，全站共用一份，避免各页面各写一份后漂移。
export const STATUS_LABELS: Record<string, string> = {
  pending_review: '待复核',
  orphan_topic: '观察区',
  active: '启用',
  degraded: '降级',
  archived: '归档',
}

export const VARIANT_LABELS: Record<string, string> = {
  normal: '规范',
  orphan: '观察区形态',
  conflict: '冲突',
  trace: '轨迹',
  snapshot: '快照',
}

export function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status
}

export function variantLabel(variant: string): string {
  return VARIANT_LABELS[variant] ?? variant
}
