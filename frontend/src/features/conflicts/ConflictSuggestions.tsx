/**
 * Displays computed resolution suggestions for a conflict.
 * A suggestion is previewed before it can change the plan.
 */

import { useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, Badge, Button, Group, Loader, Modal, Stack, Text } from '@mantine/core'
import { notifications } from '@mantine/notifications'
import { showErrorNotification } from '../../utils/errorHandling'
import {
  IconArrowRight,
  IconArrowLeft,
  IconPercentage,
  IconSwitchHorizontal,
  IconBulb,
  IconClock,
} from '@tabler/icons-react'
import {
  getAssignment,
  getAssignmentSuggestions,
  getConflictSuggestions,
  previewAssignment,
  updateAssignment,
  type ConflictSuggestion,
} from '../../api/assignments'
import type {
  Assignment,
  AssignmentCreate,
  AssignmentPreview,
  AssignmentUpdate,
  ConflictAssignmentInfo,
} from '../../types/assignment'
import { useTranslation, type Locale } from '../../i18n'
import { queryKeys } from '../../api/queryClient'
import { AssignmentPreviewSummary } from '../planning/AssignmentPreviewSummary'
import { AssignmentChangeSummary } from '../planning/AssignmentChangeSummary'
import {
  assignmentWriteConflict,
  bookingForPatch,
  formatWarning,
} from '../planning/assignmentUtils'
import { patchForSuggestion } from './suggestionChange'
import { useSettings } from '../../context/SettingsContext'
import { formatDate, formatDateTime } from '../../utils/date'

type Booking = Pick<
  ConflictAssignmentInfo,
  'resource_name' | 'start_at' | 'end_at' | 'start_date' | 'end_date'
>

type Props = (
  | {
      conflictId: string
      assignmentId?: never
      assignmentIds?: never
      bookings?: never
      alternativesOnly?: never
    }
  | {
      assignmentId: string
      assignmentIds?: never
      bookings?: never
      alternativesOnly?: boolean
      conflictId?: never
    }
  | {
      assignmentIds: string[]
      assignmentId?: never
      bookings?: never
      conflictId?: never
      alternativesOnly?: boolean
    }
  | {
      bookings: ReadonlyMap<string, Booking>
      assignmentId?: never
      assignmentIds?: never
      conflictId?: never
      alternativesOnly?: boolean
    }
) & {
  onApplied: () => void
}

const ICON_MAP = {
  shift_forward: IconArrowRight,
  shift_backward: IconArrowLeft,
  shift_into_window: IconClock,
  reduce_allocation: IconPercentage,
  swap_resource: IconSwitchHorizontal,
}

const COLOR_MAP = {
  shift_forward: 'blue',
  shift_backward: 'blue',
  shift_into_window: 'blue',
  reduce_allocation: 'orange',
  swap_resource: 'teal',
}

function buildDescription(
  s: ConflictSuggestion,
  t: (key: string, params?: Record<string, string | number>) => string,
  timeZone: string,
  locale: Locale,
): string {
  switch (s.type) {
    case 'shift_forward':
      return t('suggestions.descShiftForward', { days: s.shift_days ?? 0 })
    case 'shift_backward':
      return t('suggestions.descShiftBackward', { days: Math.abs(s.shift_days ?? 0) })
    case 'shift_into_window':
      return t('suggestions.descShiftIntoWindow', {
        time: s.new_start_at ? formatDateTime(s.new_start_at, locale, timeZone) : '—',
      })
    case 'reduce_allocation':
      return t('suggestions.descReduce', { percent: s.new_allocation_percent ?? 0 })
    case 'swap_resource':
      return t('suggestions.descSwap', { name: s.target_resource_name ?? '—' })
    default:
      return s.description
  }
}

function formatBooking(booking: Booking, locale: Locale, timeZone: string): string {
  const { resource_name, start_at, end_at, start_date, end_date } = booking
  let period: string | undefined
  if (start_at && end_at) {
    period = `${formatDateTime(start_at, locale, timeZone)} – ${formatDateTime(end_at, locale, timeZone)}`
  } else if (start_date && end_date) {
    period = `${formatDate(start_date, locale)} – ${formatDate(end_date, locale)}`
  }
  return [resource_name, period].filter(Boolean).join(' · ')
}

export function ConflictSuggestions({
  conflictId,
  assignmentId,
  assignmentIds,
  bookings,
  alternativesOnly = false,
  onApplied,
}: Props) {
  const { t, locale } = useTranslation()
  const { settings } = useSettings()
  const queryClient = useQueryClient()
  const bookingLabelId = useId()
  const [active, setActive] = useState<{
    suggestion: ConflictSuggestion
    patch: AssignmentUpdate
    before: Assignment
    after: AssignmentCreate
    result: AssignmentPreview
  } | null>(null)

  const ids = [
    ...new Set(bookings?.keys() ?? assignmentIds ?? (assignmentId ? [assignmentId] : [])),
  ].sort()
  const suggestionsKey = conflictId
    ? queryKeys.conflicts.suggestions(conflictId)
    : queryKeys.conflicts.assignmentSuggestions(ids.join(','), alternativesOnly)
  const suggestionsQuery = useQuery({
    queryKey: suggestionsKey,
    refetchOnMount: 'always',
    queryFn: async () =>
      conflictId
        ? getConflictSuggestions(conflictId)
        : (
            await Promise.all(ids.map((id) => getAssignmentSuggestions(id, alternativesOnly)))
          ).flat(),
  })
  // Merge all involved bookings before ranking: the complete fix may belong to
  // the second booking rather than the first card's original suggestion order.
  const suggestions: ConflictSuggestion[] = [...(suggestionsQuery.data ?? [])].sort(
    (a, b) =>
      (a.conflicts_after ?? Number.MAX_SAFE_INTEGER) -
      (b.conflicts_after ?? Number.MAX_SAFE_INTEGER),
  )
  const loading = suggestionsQuery.isPending

  const refreshPlan = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.assignments.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.conflicts.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.digest.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.gantt.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.planning.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.resources.all }),
    ])

  /**
   * APPLYING A SUGGESTION WRITES AN ASSIGNMENT, so it changes the plan.
   *
   * Assignments change, conflicts may disappear, and the digest and planning figures derive from both.
   * The hand-written version called `onApplied()` and left it to the parent to decide what to refresh —
   * which meant the answer depended on which screen the card happened to be rendered inside.
   *
   * `onApplied()` is still called: the parent uses it to close the card, which is presentation and not
   * data.
   */
  const previewMutation = useMutation({
    mutationFn: async (suggestion: ConflictSuggestion) => {
      const assignment = await getAssignment(suggestion.assignment_id)
      const patch = patchForSuggestion(suggestion, assignment)
      const after = bookingForPatch(assignment, patch)
      const result = await previewAssignment({ ...after, assignment_id: assignment.id })
      return { suggestion, patch, before: assignment, after, result }
    },
    onSuccess: setActive,
    onError: (error) => {
      void queryClient.invalidateQueries({ queryKey: suggestionsKey })
      showErrorNotification(error, t('common.error'), t('common.genericError'))
    },
  })

  const applyMutation = useMutation({
    mutationFn: ({
      patch,
      before,
    }: {
      suggestion: ConflictSuggestion
      patch: AssignmentUpdate
      before: Assignment
    }) => updateAssignment(before.id, { ...patch, expected_booking: bookingForPatch(before) }),
    onSuccess: async ({ warnings }, { suggestion }) => {
      const hasWarnings = warnings.length > 0
      notifications.show({
        title: t('common.saved'),
        message: hasWarnings
          ? warnings.map((warning) => formatWarning(warning, t, locale)).join(' ')
          : buildDescription(suggestion, t, settings.timeZone, locale),
        color: hasWarnings ? 'orange' : 'green',
        autoClose: hasWarnings ? 15_000 : undefined,
      })
      setActive(null)
      await refreshPlan()
      onApplied()
    },
    onError: async (error) => {
      const conflict = assignmentWriteConflict(error)
      if (conflict) {
        setActive(null)
        notifications.show({
          title: t('common.error'),
          message: t(
            conflict === 'unavailable'
              ? 'suggestions.bookingUnavailable'
              : 'suggestions.bookingChanged',
          ),
          color: 'orange',
        })
        await refreshPlan()
        return
      }
      showErrorNotification(error, t('common.error'), t('common.genericError'))
    },
  })
  const busy = previewMutation.isPending || applyMutation.isPending

  if (loading) return <Loader size="xs" />
  if (suggestionsQuery.isError)
    return (
      <Alert color="red" mt="sm">
        <Text size="sm">{t('suggestions.loadFailed')}</Text>
        <Button size="xs" variant="subtle" onClick={() => void suggestionsQuery.refetch()}>
          {t('readiness.retry')}
        </Button>
      </Alert>
    )
  if (suggestions.length === 0)
    return (
      <Text size="sm" c="dimmed" mt="sm">
        {t(alternativesOnly ? 'suggestions.noAlternatives' : 'suggestions.noneAvailable')}
      </Text>
    )

  return (
    <Stack gap="xs" mt="sm">
      <Modal
        opened={active !== null}
        onClose={() => {
          if (!applyMutation.isPending) setActive(null)
        }}
        title={
          active
            ? t('suggestions.previewAction', {
                action: buildDescription(active.suggestion, t, settings.timeZone, locale),
              })
            : ''
        }
        size="lg"
        closeOnClickOutside={!applyMutation.isPending}
        closeOnEscape={!applyMutation.isPending}
      >
        {active && (
          <Stack gap="md">
            <AssignmentChangeSummary
              before={active.before}
              after={active.after}
              preview={active.result}
            />
            <AssignmentPreviewSummary
              preview={active.result}
              disclaimer={t('suggestions.previewDisclaimer')}
            />
            {(alternativesOnly || !!active.suggestion.matched_qualifications?.length) && (
              <Text size="xs" c="dimmed">
                {t('suggestions.skillPreviewNote')}
              </Text>
            )}
            <Group justify="flex-end">
              <Button
                variant="default"
                onClick={() => setActive(null)}
                disabled={applyMutation.isPending}
              >
                {t('common.cancel')}
              </Button>
              <Button
                onClick={() =>
                  applyMutation.mutate({
                    suggestion: active.suggestion,
                    patch: active.patch,
                    before: active.before,
                  })
                }
                loading={applyMutation.isPending}
              >
                {t('suggestions.apply')}
              </Button>
            </Group>
          </Stack>
        )}
      </Modal>
      <Group gap="xs">
        <IconBulb size={14} color="var(--mantine-color-yellow-6)" />
        <Text size="xs" fw={600} c="dimmed">
          {t('suggestions.title')}
        </Text>
      </Group>
      <Text size="xs" c="dimmed">
        {t('suggestions.rankingScope')}
      </Text>
      <Stack
        component="ol"
        aria-label={t('suggestions.title')}
        gap="xs"
        m={0}
        p={0}
        style={{ listStyle: 'none' }}
      >
        {suggestions.map((s, idx) => {
          const Icon = ICON_MAP[s.type] ?? IconBulb
          const color = COLOR_MAP[s.type] ?? 'gray'
          const key = `${s.assignment_id}-${s.type}-${idx}`
          const label = t(`suggestions.type_${s.type}`)
          const desc = buildDescription(s, t, settings.timeZone, locale)
          const booking = bookings?.get(s.assignment_id)
          const original = booking && formatBooking(booking, locale, settings.timeZone)
          const originalId = original ? `${bookingLabelId}-${idx}` : undefined
          const previewing = previewMutation.isPending && previewMutation.variables === s
          return (
            <Group component="li" key={key} gap="xs" wrap="nowrap">
              <Badge size="xs" color={color} variant="light" leftSection={<Icon size={10} />}>
                {label}
              </Badge>
              <Stack gap={3} style={{ flex: 1, minWidth: 0 }}>
                {s.work_package_name && (
                  <Text size="xs" fw={600}>
                    {s.work_package_name}
                  </Text>
                )}
                <Text size="xs">{desc}</Text>
                {original && (
                  <Text id={originalId} size="xs" c="dimmed" style={{ overflowWrap: 'anywhere' }}>
                    {t('suggestions.currentBooking', { booking: original })}
                  </Text>
                )}
                {!!s.matched_qualifications?.length && (
                  <Text size="xs" c="dimmed">
                    {t('suggestions.matchedQualifications', {
                      names: s.matched_qualifications.join(', '),
                    })}
                  </Text>
                )}
                <Group gap={6}>
                  <Badge
                    size="xs"
                    variant="light"
                    color={
                      s.conflicts_after == null
                        ? 'gray'
                        : s.conflicts_after === 0
                          ? 'green'
                          : 'orange'
                    }
                  >
                    {s.conflicts_after == null
                      ? t('suggestions.impactUnavailable')
                      : t('suggestions.remainingConflicts', { count: s.conflicts_after })}
                  </Badge>
                  {s.conflicts_before != null && (
                    <Text size="xs" c="dimmed">
                      {t('suggestions.previousConflicts', { count: s.conflicts_before })}
                    </Text>
                  )}
                </Group>
              </Stack>
              <Button
                size="compact-xs"
                variant="light"
                color={color}
                aria-describedby={originalId}
                aria-disabled={busy}
                data-disabled={busy || undefined}
                aria-busy={previewing}
                leftSection={previewing ? <Loader size="xs" /> : undefined}
                onClick={() => {
                  // Keep DOM focus while loading so the modal can restore it on dismissal.
                  if (busy) return
                  setActive(null)
                  previewMutation.mutate(s)
                }}
              >
                {t('assignmentForm.preview')}
              </Button>
            </Group>
          )
        })}
      </Stack>
    </Stack>
  )
}
