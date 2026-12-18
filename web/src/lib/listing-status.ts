import type { ListingStatus } from "@/lib/api"

export const LISTING_STATUS_ORDER: ListingStatus[] = ["inactive", "active", "sold"]

export const LISTING_STATUSES: Record<ListingStatus, { label: string; className: string }> = {
  inactive: { label: "Inactive", className: "bg-muted text-muted-foreground" },
  active: { label: "Active", className: "bg-amber-500 text-white" },
  sold: { label: "Sold", className: "bg-green-600 text-white" },
}
