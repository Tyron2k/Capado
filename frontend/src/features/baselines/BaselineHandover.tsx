import { List, Paper, Stack, Text, Title } from '@mantine/core'

import type { BaselineDiff } from '../../api/baselines'
import { useSettings } from '../../context/SettingsContext'
import { useTranslation } from '../../i18n'
import { formatDate } from '../../utils/date'

export function BaselineHandover({ handover }: { handover: BaselineDiff['handover'] }) {
  const { t } = useTranslation()
  const { settings } = useSettings()
  const date = (value: string) => formatDate(value, settings.locale)
  const window = (start: string, end: string) =>
    start === end ? date(start) : `${date(start)} – ${date(end)}`

  return (
    <Paper component="section" aria-label={t('baselines.handoverTitle')} withBorder p="md">
      <Stack gap="sm">
        <Title order={3} size="h4">
          {t('baselines.handoverTitle')}
        </Title>
        <div>
          <Title order={4} size="h5">
            {t('baselines.handoverRisks')}
          </Title>
          <Text size="sm" c="dimmed">
            {t('baselines.handoverRiskScope')}
          </Text>
          {handover.new_commitment_risks.length > 0 ? (
            <List size="sm">
              {handover.new_commitment_risks.map((risk) => (
                <List.Item key={risk.project_id}>
                  <Text span fw={600}>
                    {risk.name}
                  </Text>
                  {' · '}
                  {t('baselines.handoverRiskDates', {
                    end: date(risk.planned_end),
                    commitment: date(risk.commitment),
                  })}
                </List.Item>
              ))}
            </List>
          ) : (
            <Text size="sm">{t('baselines.handoverNoRisks')}</Text>
          )}
          {handover.unassessed_commitments > 0 && (
            <Text size="sm" c="dimmed">
              {t('baselines.handoverUnknownRisks', { count: handover.unassessed_commitments })}
            </Text>
          )}
        </div>
        <div>
          <Title order={4} size="h5">
            {t('baselines.handoverMoves')}
          </Title>
          {handover.moved_work_packages.length > 0 ? (
            <List size="sm">
              {handover.moved_work_packages.map((move) => (
                <List.Item key={move.work_package_id}>
                  <Text span fw={600}>
                    {move.name}
                  </Text>
                  {move.project_name ? ` (${move.project_name})` : ''}
                  {' · '}
                  {window(move.previous_start, move.previous_end)} →{' '}
                  {window(move.planned_start, move.planned_end)}
                </List.Item>
              ))}
            </List>
          ) : (
            <Text size="sm">{t('baselines.handoverNoMoves')}</Text>
          )}
        </div>
        <div>
          <Title order={4} size="h5">
            {t('baselines.handoverCapacity')}
          </Title>
          {handover.cleared_capacity_windows === null ? (
            <Text size="sm">{t('baselines.handoverUnknownCapacity')}</Text>
          ) : handover.cleared_capacity_windows.length === 0 ? (
            <Text size="sm">{t('baselines.handoverNoClearedCapacity')}</Text>
          ) : (
            <List size="sm">
              {handover.cleared_capacity_windows.map((item, index) => (
                <List.Item
                  key={`${item.resource_id}-${item.start_date}-${item.end_date}-${item.cause}-${index}`}
                >
                  <Text span fw={600}>
                    {item.resource_name}
                  </Text>
                  {' · '}
                  {window(item.start_date, item.end_date)}
                  {' · '}
                  {t(`assignmentForm.conflictCause.${item.cause}`)}
                </List.Item>
              ))}
            </List>
          )}
          <Text size="sm" c="dimmed">
            {t('baselines.handoverCapacityScope')}
          </Text>
        </div>
      </Stack>
    </Paper>
  )
}
