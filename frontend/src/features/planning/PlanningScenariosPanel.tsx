import { useState } from 'react'
import {
  Alert,
  Badge,
  Button,
  Group,
  Paper,
  Select,
  SimpleGrid,
  Stack,
  Text,
  TextInput,
} from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import type { ApiResponse } from '../../api/contracts'
import apiClient from '../../api/client'
import { useTranslation } from '../../i18n'
import { formatDate, formatDateTime } from '../../utils/date'
import { SectionHeader } from '../../components/layout'

const path = '/api/planning/scenarios'

export function PlanningScenariosPanel() {
  const { t, locale } = useTranslation()
  const [machine, setMachine] = useState<string | null>(null)
  const [outageStart, setOutageStart] = useState('')
  const [outageEnd, setOutageEnd] = useState('')
  const [workPackage, setWorkPackage] = useState<string | null>(null)
  const [earliest, setEarliest] = useState('')
  const machines = useQuery({
    queryKey: ['planning', 'scenario-machines'],
    queryFn: async ({ signal }) =>
      (
        await apiClient.get<ApiResponse<'/api/planning/scenarios/machines', 'get'>>(
          `${path}/machines`,
          { signal },
        )
      ).data,
  })
  const packages = useQuery({
    queryKey: ['planning', 'scenario-packages'],
    queryFn: async ({ signal }) =>
      (
        await apiClient.get<ApiResponse<'/api/planning/scenarios/work-packages', 'get'>>(
          `${path}/work-packages`,
          { signal },
        )
      ).data,
  })
  const outage = useMutation({
    mutationFn: async (params: { resource_id: string; start: string; end: string }) =>
      (
        await apiClient.get<ApiResponse<'/api/planning/scenarios/machine-outage', 'get'>>(
          `${path}/machine-outage`,
          { params },
        )
      ).data,
  })
  const options = useMutation({
    mutationFn: async (params: { work_package_id: string; earliest: string }) =>
      (
        await apiClient.get<ApiResponse<'/api/planning/scenarios/start-options', 'get'>>(
          `${path}/start-options`,
          { params },
        )
      ).data,
  })
  const dates = (date: string) => formatDate(date, locale)
  const time = (instant: string) => formatDateTime(instant, locale, 'Europe/Berlin', true)
  const picklistsFailed = machines.isError || packages.isError

  return (
    <Stack gap="lg">
      <Alert>{t('scenarios.readOnly')}</Alert>
      {picklistsFailed && (
        <Alert color="red">
          <Group>
            {t('scenarios.choicesFailed')}
            <Button
              variant="subtle"
              onClick={() => {
                void machines.refetch()
                void packages.refetch()
              }}
            >
              {t('readiness.retry')}
            </Button>
          </Group>
        </Alert>
      )}
      <Paper withBorder p="md" radius="md">
        <Stack>
          <SectionHeader title={t('scenarios.outage')} />
          <Text size="sm" c="dimmed">
            {t('scenarios.outageScope')}
          </Text>
          <form
            onSubmit={(event) => {
              event.preventDefault()
              if (machine && outageStart && outageEnd && !outage.isPending)
                outage.mutate({ resource_id: machine, start: outageStart, end: outageEnd })
            }}
          >
            <Stack>
              <Select
                label={t('scenarios.machine')}
                searchable
                value={machine}
                disabled={machines.isPending || outage.isPending}
                onChange={(v) => {
                  setMachine(v)
                  outage.reset()
                }}
                data={(machines.data ?? []).map((r) => ({ value: r.id, label: r.name }))}
              />
              <SimpleGrid cols={{ base: 1, sm: 2 }}>
                <TextInput
                  type="date"
                  label={t('scenarios.outageFrom')}
                  value={outageStart}
                  required
                  disabled={outage.isPending}
                  onChange={(e) => {
                    setOutageStart(e.currentTarget.value)
                    outage.reset()
                  }}
                />
                <TextInput
                  type="date"
                  label={t('scenarios.outageThrough')}
                  value={outageEnd}
                  min={outageStart}
                  required
                  disabled={outage.isPending}
                  onChange={(e) => {
                    setOutageEnd(e.currentTarget.value)
                    outage.reset()
                  }}
                />
              </SimpleGrid>
              <Button
                type="submit"
                loading={outage.isPending}
                disabled={!machine || !outageStart || !outageEnd || outageEnd < outageStart}
                style={{ alignSelf: 'start' }}
              >
                {t('scenarios.previewOutage')}
              </Button>
            </Stack>
          </form>
          {outage.isError && <Alert color="red">{t('scenarios.failed')}</Alert>}
          {outage.data && (
            <Stack data-testid="outage-preview" role="status">
              {!outage.data.impacts.length && <Text>{t('scenarios.noImpact')}</Text>}
              {outage.data.impacts.map((impact) => (
                <Paper withBorder p="sm" key={impact.assignment_id}>
                  <Text fw={600}>
                    {impact.project_name} · {impact.work_package_name}
                  </Text>
                  <Text size="sm">
                    {time(impact.start_at)} → {time(impact.end_at)}
                  </Text>
                  <Text size="sm">
                    {impact.replacements.length
                      ? t('scenarios.replacements', {
                          names: impact.replacements.map((r) => r.name).join(', '),
                        })
                      : t('scenarios.noReplacement')}
                  </Text>
                  {impact.joint_capacity === 'unchecked' && (
                    <Text size="sm">{t('scenarios.jointUnchecked')}</Text>
                  )}
                  {impact.joint_capacity === 'insufficient' && impact.replacements.length > 0 && (
                    <Text size="sm">{t('scenarios.jointInsufficient')}</Text>
                  )}
                  {impact.commitment && (
                    <Badge color={impact.commitment_at_risk ? 'orange' : 'gray'} variant="light">
                      {t(impact.commitment_at_risk ? 'scenarios.risk' : 'scenarios.commitment', {
                        date: dates(impact.commitment),
                      })}
                    </Badge>
                  )}
                </Paper>
              ))}
            </Stack>
          )}
        </Stack>
      </Paper>
      <Paper withBorder p="md" radius="md">
        <Stack>
          <SectionHeader title={t('scenarios.startDates')} />
          <Text size="sm" c="dimmed">
            {t('scenarios.startScope')}
          </Text>
          <form
            onSubmit={(event) => {
              event.preventDefault()
              if (workPackage && earliest && !options.isPending)
                options.mutate({ work_package_id: workPackage, earliest })
            }}
          >
            <Stack>
              <Select
                label={t('scenarios.package')}
                searchable
                value={workPackage}
                disabled={packages.isPending || options.isPending}
                onChange={(v) => {
                  setWorkPackage(v)
                  options.reset()
                }}
                data={(packages.data ?? []).map((p) => ({
                  value: p.id,
                  label: `${p.project_name} · ${p.name}`,
                }))}
              />
              <TextInput
                type="date"
                label={t('scenarios.earliest')}
                value={earliest}
                required
                disabled={options.isPending}
                onChange={(e) => {
                  setEarliest(e.currentTarget.value)
                  options.reset()
                }}
              />
              <Button
                type="submit"
                loading={options.isPending}
                disabled={!workPackage || !earliest}
                style={{ alignSelf: 'start' }}
              >
                {t('scenarios.findStarts')}
              </Button>
            </Stack>
          </form>
          {options.isError && <Alert color="red">{t('scenarios.failed')}</Alert>}
          {options.data && (
            <Stack data-testid="start-options" role="status">
              {!options.data.options.length && (
                <Text>{t('scenarios.noOptions', { date: dates(options.data.search_end) })}</Text>
              )}
              {options.data.options.map((option) => (
                <Group key={option.start} gap="xs">
                  <Text fw={600}>
                    {dates(option.start)} → {dates(option.end)}
                  </Text>
                  {option.outside_project_window && (
                    <Badge color="orange" variant="light">
                      {t('scenarios.outsideProject')}
                    </Badge>
                  )}
                  {option.after_commitment && (
                    <Badge color="orange" variant="light">
                      {t('scenarios.afterCommitment')}
                    </Badge>
                  )}
                </Group>
              ))}
              {!!options.data.rejected.length && (
                <details open={!options.data.options.length}>
                  <summary>{t('scenarios.rejected')}</summary>
                  <ul>
                    {options.data.rejected.map(({ start, reasons }) => (
                      <li key={start}>
                        {dates(start)}:{' '}
                        {reasons.map((reason) => t(`scenarios.reason.${reason}`)).join('; ')}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </Stack>
          )}
        </Stack>
      </Paper>
    </Stack>
  )
}
