import React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SettingsForm } from './settings-form';

const settings: any = { telegram:{folder_name:'Вакансии',history_days:7,monitoring_enabled:true,additional_channels:[],channels:[]}, filters:{keywords:['go'],exclude_keywords:[],text_hash_ttl_days:30,queue_maxsize:1000,workers:1}, mistral:{model:'ministral-3b-2512',temperature:.1,max_attempts:2}, sheets:{output_timezone:'Europe/Moscow',full_title:'Полные',short_title:'Краткие'}, retention:{logs_days:30,errors_days:90,operations_days:90,metrics_days:90}, alerts:{enabled:false,heartbeat_stale_seconds:120,queue_warning_percent:80,error_streak_threshold:3,error_window_seconds:900,no_export_seconds:21600,cooldown_seconds:3600} };
afterEach(cleanup);
describe('SettingsForm', () => { it('shows validation error and unsaved state for empty keywords', async () => { render(<SettingsForm settings={settings} onSave={vi.fn()} />); fireEvent.change(screen.getByLabelText('Ключевые слова через запятую'), {target:{value:''}}); fireEvent.click(screen.getByRole('button',{name:'Сохранить изменения'})); expect(await screen.findByText('Укажите хотя бы одно ключевое слово')).toBeInTheDocument(); expect(screen.getByText('Есть несохранённые изменения')).toBeInTheDocument(); }); });

it('converts numeric input before saving and rejects out-of-range values', async () => {
  const onSave = vi.fn().mockResolvedValue(undefined);
  render(<SettingsForm settings={settings} onSave={onSave} />);
  const history = screen.getByLabelText('История, дней');
  fireEvent.change(history, {target:{value:'91'}});
  await act(async () => { fireEvent.click(screen.getByRole('button', {name:'Сохранить изменения'})); });
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(onSave).not.toHaveBeenCalled();
  fireEvent.change(history, {target:{value:'12'}});
  fireEvent.click(screen.getByRole('button', {name:'Сохранить изменения'}));
  expect(await screen.findByRole('dialog')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name:'Подтвердить'}));
  await waitFor(() => expect(onSave).toHaveBeenCalledWith(expect.objectContaining({telegram:expect.objectContaining({history_days:12})})));
});
