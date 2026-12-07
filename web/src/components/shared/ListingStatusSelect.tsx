import { useMutation, useQueryClient } from "@tanstack/react-query"
import { toast } from "sonner"

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { api, type Listing, type ListingStatus } from "@/lib/api"
import { LISTING_STATUS_ORDER, LISTING_STATUSES } from "@/lib/listing-status"
import { cn } from "@/lib/utils"

// Saves right away, like `StatusSelect` for purchased items.
export function ListingStatusSelect({ listing }: { listing: Listing }) {
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: (status: ListingStatus) => api.updateListing(listing.id, { status }),
    onError: () => toast.error("Failed to update listing status"),
    // Prefix match: the list pages (and counts) and this listing.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["listings"] }),
  })
  // Show the new value right away; fall back to the server value on error.
  const status = mutation.isPending ? mutation.variables : listing.status

  return (
    <Select
      value={status}
      onValueChange={(value) => mutation.mutate(value as ListingStatus)}
      disabled={mutation.isPending}
    >
      <SelectTrigger
        aria-label="Listing status"
        className={cn("w-28 border-0 font-semibold", LISTING_STATUSES[status].className)}
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {LISTING_STATUS_ORDER.map((s) => (
          <SelectItem key={s} value={s}>
            {LISTING_STATUSES[s].label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
