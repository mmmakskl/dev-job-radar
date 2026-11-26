import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PremiumSearchPanel, premiumStates } from './premium-search-panel';
import { premiumApi, type PremiumRun, type PremiumResult } from '../lib/api';

vi.mock('../lib/api',()=>({premiumApi:{runs:vi.fn(),run:vi.fn(),results:vi.fn(),create:vi.fn(),cancel:vi.fn(),action:vi.fn()}}));
const capabilities={enabled:true,publisher_configured:true,weekly_search_limit:null,profile_max_search_posts:10000,catalog_profile_filters:false,profile_directions:[],tracks:[{key:'go',label:'Go / Golang',confidence_threshold:90}]};
const run:PremiumRun={search_run_id:'run1',query:'Golang',track:'go',mode:'preview',status:'completed',phase:'finished',cancel_requested:0,retry_at:null,error_reason:null,quota:{remains:5},metrics:{found:4,llm_analyzed:2},include_review:true,created_at:'2026-09-11T12:00:00Z'};
const result:PremiumResult={can_persist:true,result_id:'r1',post_link:'https://t.me/public_jobs/1',channel_username:'public_jobs',channel_name:'Public jobs',published_at:'2026-09-11T12:00:00Z',title:'Go developer',company:'Company',summary:'Backend role',status:'accepted',decision_reason:'llm_accepted',confidence:95,track:'go',go_role_strength:'primary',language:'ru',group_id:null,action_state:'idle',action_error:null,delivery_state:'pending'};
beforeEach(()=>{vi.resetAllMocks();vi.mocked(premiumApi.runs).mockResolvedValue({items:[run]});vi.mocked(premiumApi.run).mockResolvedValue(run);vi.mocked(premiumApi.results).mockResolvedValue({items:[result],total:1,offset:0,limit:25});vi.mocked(premiumApi.create).mockResolvedValue(run);vi.mocked(premiumApi.action).mockResolvedValue({item:{...result,action_state:'queued'},restart_required:false});});
afterEach(()=>{cleanup();vi.useRealTimers();});

describe('Premium search',()=>{
  it('explains the daily analysis limit on a partial search',async()=>{
    vi.mocked(premiumApi.run).mockResolvedValue({...run,status:'completed_with_errors',error_reason:'llm_quota_exhausted'});
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    expect(await screen.findByText('Дневной лимит анализа исчерпан; он обновится в 00:00 UTC.')).toBeInTheDocument();
  });
  it('shows profile coverage without an application weekly quota',async()=>{
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    expect(await screen.findByText('Без недельной квоты приложения')).toBeInTheDocument();
    expect(screen.getByText('до 10 000 сообщений для профиля · 1–7 дней')).toBeInTheDocument();
  });
  it('shows the actual profile query variants',async()=>{
    vi.mocked(premiumApi.run).mockResolvedValue({...run,track:'catalog',search_queries:['devops','sre']});
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    expect(await screen.findByText('Варианты поиска: devops · sre')).toBeInTheDocument();
  });
  it('makes the Telegram source and result actions easy to find',async()=>{
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    expect(await screen.findByRole('link',{name:/открыть вакансию в telegram/i})).toHaveAttribute('href','https://t.me/public_jobs/1');
    expect(screen.getByRole('combobox',{name:'Действия с вакансией «Go developer»'})).toHaveTextContent('Опубликовать');
  });
  it('queues a source directly and shows feedback on the vacancy',async()=>{
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    fireEvent.change(await screen.findByRole('combobox',{name:'Действия с вакансией «Go developer»'}),{target:{value:'add_public_source'}});
    await waitFor(()=>expect(premiumApi.action).toHaveBeenCalledWith('r1','add_public_source'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(await screen.findByText(/Добавление источника поставлено в очередь/)).toBeInTheDocument();
  });
  it('shows a source error beside the vacancy',async()=>{
    vi.mocked(premiumApi.action).mockRejectedValue(new Error('Источник недоступен'));
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    fireEvent.change(await screen.findByRole('combobox',{name:'Действия с вакансией «Go developer»'}),{target:{value:'add_public_source'}});
    expect(await screen.findByRole('alert')).toHaveTextContent('Источник недоступен');
  });
  it.each(['accepted','review','saved'])('confirms publication of a %s card',async(status)=>{
    vi.mocked(premiumApi.results).mockResolvedValue({items:[{...result,status,confidence:60}],total:1,offset:0,limit:25});
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    fireEvent.change(await screen.findByRole('combobox',{name:'Действия с вакансией «Go developer»'}),{target:{value:'publish'}});
    expect(premiumApi.action).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button',{name:'Подтвердить'}));
    await waitFor(()=>expect(premiumApi.action).toHaveBeenCalledWith('r1','publish'));
    expect(await screen.findByText('Действие поставлено в очередь: Опубликовать в Candidate Bot')).toBeInTheDocument();
  });
  it.each(['duplicate','published'])('does not offer publication of a %s card',async(status)=>{
    vi.mocked(premiumApi.results).mockResolvedValue({items:[{...result,status,can_persist:false}],total:1,offset:0,limit:25});
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    await screen.findByText('Go developer');
    expect(screen.queryByRole('option',{name:'Опубликовать в Candidate Bot'})).not.toBeInTheDocument();
  });
  it('offers manual publication for a rejected card with a source post',async()=>{
    vi.mocked(premiumApi.results).mockResolvedValue({items:[{...result,status:'rejected',can_persist:true}],total:1,offset:0,limit:25});
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    expect(await screen.findByRole('option',{name:'Опубликовать в Candidate Bot'})).toBeEnabled();
  });
  it('hides Go strength for catalog vacancies',async()=>{vi.mocked(premiumApi.results).mockResolvedValue({items:[{...result,track:'catalog'}],total:1,offset:0,limit:25});render(<PremiumSearchPanel capabilities={capabilities}/>);await screen.findByText('Go developer');expect(screen.queryByText('Go: primary')).not.toBeInTheDocument();});
  it('explains unavailable analysis',async()=>{
    vi.mocked(premiumApi.results).mockResolvedValue({items:[{...result,status:'review',can_persist:false}],total:1,offset:0,limit:25});
    render(<PremiumSearchPanel capabilities={capabilities}/>);
    expect(await screen.findByText(/Публикация недоступна: нет исходного текста/)).toBeInTheDocument();
    expect(screen.queryByRole('option',{name:'Опубликовать в Candidate Bot'})).not.toBeInTheDocument();
    expect(screen.getByText(/Публикация недоступна: нет исходного текста/)).toBeInTheDocument();
  });
  it('does not load anything when disabled',()=>{render(<PremiumSearchPanel capabilities={null}/>);expect(screen.getByText('Экспериментальный поиск отключён.')).toBeInTheDocument();expect(premiumApi.runs).not.toHaveBeenCalled();});
  it('shows empty history',async()=>{vi.mocked(premiumApi.runs).mockResolvedValue({items:[]});render(<PremiumSearchPanel capabilities={capabilities}/>);expect(await screen.findByText('Поисков ещё нет. Начните с предпросмотра.')).toBeInTheDocument();});
  it('validates a form and confirms before queueing',async()=>{render(<PremiumSearchPanel capabilities={capabilities}/>);const input=screen.getByLabelText('Поисковый запрос');fireEvent.change(input,{target:{value:'ab'}});fireEvent.submit(input.closest('form')!);expect(screen.getByRole('alert')).toHaveTextContent('Укажите запрос');expect(premiumApi.create).not.toHaveBeenCalled();fireEvent.change(input,{target:{value:'Go jobs'}});fireEvent.submit(input.closest('form')!);expect(screen.getByRole('dialog')).toBeInTheDocument();expect(premiumApi.create).not.toHaveBeenCalled();fireEvent.click(screen.getByRole('button',{name:'Подтвердить'}));await waitFor(()=>expect(premiumApi.create).toHaveBeenCalledWith(expect.objectContaining({query:'Go jobs',result_limit:50,period_days:7})));});
  it.each(['queued','quota_check','searching','analyzing','flood_wait','completed','completed_with_errors','failed','cancelled'])('shows %s state',async(state)=>{vi.mocked(premiumApi.run).mockResolvedValue({...run,status:['quota_check','searching','analyzing','flood_wait'].includes(state)?'running':state,phase:state});render(<PremiumSearchPanel capabilities={capabilities}/>);expect(await screen.findByText(premiumStates[state],{exact:false,selector:'[role=status]'})).toBeInTheDocument();});
  it('shows quota and reset and aggregate metrics',async()=>{vi.mocked(premiumApi.run).mockResolvedValue({...run,status:'failed',error_reason:'free_quota_exhausted',quota:{remains:0,reset_at:'2026-09-12T00:00:00Z'}});render(<PremiumSearchPanel capabilities={capabilities}/>);expect(await screen.findByText('Бесплатная квота исчерпана. Stars не списываются.')).toBeInTheDocument();expect(screen.getByText((_,element)=>element?.tagName==='SPAN'&&element.textContent?.includes('Бесплатных запросов: 0')===true)).toBeInTheDocument();expect(screen.getByText('Вызовы Mistral')).toBeInTheDocument();expect(screen.getByText('4',{selector:'dd'})).toBeInTheDocument();});
  it('filters and confirms manual actions without optimistic publication',async()=>{render(<PremiumSearchPanel capabilities={capabilities}/>);await screen.findByText('Go developer');fireEvent.change(screen.getByLabelText('Показать'),{target:{value:'review'}});await waitFor(()=>expect(premiumApi.results).toHaveBeenCalledWith('run1','review',0));fireEvent.change(screen.getByRole('combobox',{name:'Действия с вакансией «Go developer»'}),{target:{value:'save'}});expect(premiumApi.action).not.toHaveBeenCalled();fireEvent.click(screen.getByRole('button',{name:'Подтвердить'}));await waitFor(()=>expect(premiumApi.action).toHaveBeenCalledWith('r1','save'));expect(await screen.findByText('Действие поставлено в очередь: Сохранить в таблицы')).toBeInTheDocument();expect(screen.queryByText('Опубликован',{selector:'p'})).not.toBeInTheDocument();});
  it('disables pending actions and unavailable publishing',async()=>{vi.mocked(premiumApi.results).mockResolvedValue({items:[{...result,action_state:'queued'}],total:1,offset:0,limit:25});render(<PremiumSearchPanel capabilities={{...capabilities,publisher_configured:false}}/>);expect(await screen.findByText('Действие в очереди…')).toBeInTheDocument();expect(screen.getByRole('combobox',{name:'Действия с вакансией «Go developer»'})).toBeDisabled();expect(screen.getByRole('option',{name:'Опубликовать в Candidate Bot'})).toBeDisabled();expect(screen.getByText('Публикация недоступна: Candidate Bot не настроен.')).toBeInTheDocument();});
  it('shows empty filtered results and cancelling',async()=>{vi.mocked(premiumApi.run).mockResolvedValue({...run,status:'running',phase:'analyzing',cancel_requested:1});vi.mocked(premiumApi.results).mockResolvedValue({items:[],total:0,offset:0,limit:25});render(<PremiumSearchPanel capabilities={capabilities}/>);expect(await screen.findByText(/Отмена запрошена/)).toBeInTheDocument();expect(screen.getByRole('combobox',{name:'Действия с поиском'})).toBeDisabled();expect(screen.getByText('Результатов для выбранного фильтра пока нет.')).toBeInTheDocument();});
  it('polls every two seconds and cleans up on unmount',async()=>{vi.useFakeTimers();vi.mocked(premiumApi.run).mockResolvedValue({...run,status:'running',phase:'analyzing'});let view:ReturnType<typeof render>;await act(async()=>{view=render(<PremiumSearchPanel capabilities={capabilities}/>);});expect(premiumApi.run).toHaveBeenCalledTimes(1);await act(async()=>{await vi.advanceTimersByTimeAsync(2000);});expect(premiumApi.run).toHaveBeenCalledTimes(2);view!.unmount();await act(async()=>{await vi.advanceTimersByTimeAsync(6000);});expect(premiumApi.run).toHaveBeenCalledTimes(2);});
  it('shows network failures without removing the form',async()=>{vi.mocked(premiumApi.run).mockRejectedValue(new Error('Соединение прервано'));render(<PremiumSearchPanel capabilities={capabilities}/>);expect(await screen.findByRole('alert')).toHaveTextContent('Соединение прервано');expect(screen.getByRole('button',{name:'Запустить поиск'})).toBeEnabled();});
});
