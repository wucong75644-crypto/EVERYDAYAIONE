import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { useAuthStore } from '../../stores/useAuthStore';
import DetailPage from '../DetailPage';
import { ApiRequestError } from '../../services/api';
import { useDetailPageStore } from '../../stores/useDetailPageStore';
import { getDetailProject, listDetailProjects, createDetailProject, getDetailCapabilities, removeDetailImage, saveDetailSettings } from '../../services/detailProject';
import { generateRequirementSuggestions } from '../../services/ecomRequirement';

vi.mock('../../services/detailProject', () => ({
  createDetailProject:vi.fn(),listDetailProjects:vi.fn(),refreshDetailTaskStatuses:vi.fn(), getDetailCapabilities: vi.fn(), getDetailProject: vi.fn(),startDetailProject:vi.fn(),archiveDetailProject:vi.fn(),
  attachDetailImage: vi.fn(), removeDetailImage: vi.fn(), saveDetailSettings: vi.fn(),
}));

vi.mock('../../services/ecomRequirement', () => ({
  generateRequirementSuggestions: vi.fn(),
}));

vi.mock('../../components/motion/PageTransition', () => ({
  PageTransition: ({ children, className }: { children: React.ReactNode; className?: string }) => (
    <div className={className}>{children}</div>
  ),
}));

function renderPage() {
  return render(<MemoryRouter><DetailPage /></MemoryRouter>);
}

describe('DetailPage 页面骨架', () => {
  const initialAuth = useAuthStore.getState();
  afterAll(() => useAuthStore.setState(initialAuth));
  beforeEach(() => {
    // 保持既有个人草稿作用域，同时让依赖使用真实的 Zustand 订阅。
    useAuthStore.setState({ user: {
      id: '', nickname: '测试用户', credits: 100, role: 'user',
      avatar_url: null, phone: null, created_at: '2026-10-10T00:00:00Z',
    } });
    useDetailPageStore.getState().reset();localStorage.clear();
    vi.mocked(listDetailProjects).mockResolvedValue({items:[],next_cursor:null});
    vi.mocked(createDetailProject).mockResolvedValue({id:"empty",version:1,content_type:"default",platform:"taobao",requirement:"",language:"zh-CN",aspect_ratio:"1:1",quality:"1k",image_count:14,status:"draft",images:[]});
    vi.mocked(getDetailProject).mockResolvedValue(null);
    vi.mocked(getDetailCapabilities).mockResolvedValue({enabled:true,prompt_models:[{id:'gemini-3.8-flash',name:'Gemini 3.8 Flash',available:true,reason:null},{id:'kimi-k3',name:'Kimi K3',available:true,reason:null}],image_models:[]});
    vi.mocked(generateRequirementSuggestions).mockReset();
  });

  it('显示任务栏和固定创作设置、默认数量和模型选择', async () => {
    renderPage();
    await waitFor(() => expect(useDetailPageStore.getState().isHydrating).toBe(false));
    expect(screen.getByRole('button',{name:'生成数量'})).toHaveTextContent('14张');
    expect(screen.getByRole('button',{name:'提示词模型'})).toHaveTextContent('Kimi K3');
    expect(screen.getByText('上传产品图并填写要求后，点击“开始生成”开始')).toBeInTheDocument();
    expect(screen.queryByText('确认图片规划')).not.toBeInTheDocument();
  });

  it('详情仍在等待时立即切换摘要，晚到的请求不能覆盖最后点击的任务',async()=>{
    const initial={id:'empty',version:1,content_type:'default' as const,platform:'taobao' as const,
      requirement:'',language:'zh-CN' as const,aspect_ratio:'1:1',quality:'1k' as const,image_count:14,status:'draft',images:[]};
    const task=(id:string,title:string,count:number)=>({
      id,title,created_at:'2026-10-10',content_type:'main_images' as const,status:'generating',
      display_status:'generating' as const,expected_count:6,completed_count:count,
      thumbnail_url:null,stage:3,recovery_waiting:false,
    });
    const a={...initial,id:'A',requirement:'A 的创作要求'};
    const b={...initial,id:'B',requirement:'B 的创作要求'};
    const c={...initial,id:'C',requirement:'C 的创作要求'};
    vi.mocked(listDetailProjects).mockResolvedValue({items:[task('A','任务甲',1),task('B','任务乙',2),task('C','任务丙',3)],next_cursor:null});
    let finishB!:(project:typeof b)=>void;
    let finishC!:(project:typeof c)=>void;
    vi.mocked(getDetailProject).mockImplementation(id=>{
      if(id==='B')return new Promise(resolve=>{finishB=resolve;});
      if(id==='C')return new Promise(resolve=>{finishC=resolve;});
      return Promise.resolve(a);
    });
    renderPage();
    await screen.findByDisplayValue('A 的创作要求');
    const second=screen.getByRole('button',{name:/任务乙/});
    const third=screen.getByRole('button',{name:/任务丙/});
    fireEvent.click(second);
    expect(second).toHaveAttribute('aria-current','true');
    expect(screen.getByText(/正在加载「任务乙」.*已完成 2\/6/)).toBeInTheDocument();
    expect(screen.queryByDisplayValue('A 的创作要求')).not.toBeInTheDocument();
    const oldSignal=vi.mocked(getDetailProject).mock.calls.find(([id])=>id==='B')?.[1];
    expect(third).toBeEnabled();
    fireEvent.click(third);
    expect(oldSignal?.aborted).toBe(true);
    expect(third).toHaveAttribute('aria-current','true');
    expect(screen.getByText(/正在加载「任务丙」.*已完成 3\/6/)).toBeInTheDocument();
    await act(async()=>{finishC(c);});
    await act(async()=>{finishB(b);});
    expect(screen.getByDisplayValue('C 的创作要求')).toBeInTheDocument();
    expect(third).toHaveAttribute('aria-current','true');
  });

  it('卸载只取消页面订阅并清理页面状态', () => {
    const {unmount}=renderPage();unmount();
    expect(useDetailPageStore.getState().groups).toEqual([]);
  });

  it.each(['completed','failed'])('已结束状态 %s 开放全部设置、图片和帮写，保留历史后再次生成',async status=>{
    renderPage();await waitFor(()=>expect(useDetailPageStore.getState().isHydrating).toBe(false));
    act(()=>useDetailPageStore.setState({status,images:[{id:'image',category:'product',status:'ready',previewUrl:'a.png',error:null}]}));
    const input=screen.getByRole('textbox',{name:'产品信息与创作要求'});expect(input).toBeEnabled();
    fireEvent.change(input,{target:{value:'换成新的风格'}});
    expect(useDetailPageStore.getState().form.requirement).toBe('换成新的风格');
    expect(screen.getByRole('button',{name:'再次生成'})).toBeEnabled();
    for(const name of ['目标平台','目标语言','尺寸比例','清晰度','生成数量','提示词模型','上传图片','工作区','AI 帮写']){
      expect(screen.getByRole('button',{name,exact:true})).toBeEnabled();
    }
    expect(screen.getByRole('button',{name:'删除 图片'})).toBeEnabled();
    fireEvent.click(screen.getByRole('button',{name:'详情图',exact:true}));
    expect(useDetailPageStore.getState().form).toMatchObject({contentType:'detail_page',aspectRatio:'3:4',count:7});
    fireEvent.keyDown(screen.getByRole('button',{name:'清晰度'}),{key:'ArrowDown'});
    fireEvent.click(screen.getByText('2K 高清'));
    expect(useDetailPageStore.getState().form.quality).toBe('2k');
  });

  it.each(['draft','completed','failed'])('%s 状态帮写可打开并将产品、卖点、风格和回答回填输入框', async status => {
    vi.mocked(listDetailProjects).mockResolvedValue({items:[{id:'project-1',title:'产品',created_at:'2026-10-10',content_type:'main_image',status:'draft',display_status:'draft',expected_count:1,completed_count:0,thumbnail_url:null,stage:null,recovery_waiting:false}],next_cursor:null});
    vi.mocked(getDetailProject).mockResolvedValue({
      id: 'project-1', version: 1, status, content_type: 'main_image', platform: 'auto', requirement: '需要清楚展示商品',
      language: 'zh-CN', aspect_ratio: '1:1', quality: '1k', image_count: 1,
      images: [{ id: 'image-1', category: 'product', workspace_path: 'uploads/product.png', sort_order: 0, status: 'ready', original_url: 'product.png', thumbnail_url: null }],
    });
    vi.mocked(generateRequirementSuggestions).mockResolvedValue({
      success: true,
      data: {
        product_description: '突出已确认卖点',
        selling_points: [{feature:'书本式结构',benefit:'便于整理',benefit_basis:'inferred'}],
        creative_requirements: [{topic:'背景',text:'米白背景',basis:'suggested'}],
        supplement_questions: [{ question: '本体尺寸是多少？', why: '补充规格', can_skip: true }],
      },
      error: null,
      meta: { model: 'test', fallback_used: false, latency_ms: 10, project_version: 1 },
    });

    renderPage();
    const assistButton = await screen.findByRole('button', { name: 'AI 帮写' });
    await waitFor(() => expect(assistButton).toBeEnabled());
    fireEvent.click(assistButton);

    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    await screen.findByDisplayValue('突出已确认卖点');
    fireEvent.change(screen.getByLabelText('产品细节与规格'), { target: { value: 'A6活页本，可替换内芯' } });
    fireEvent.change(screen.getByLabelText('卖点1价值'), { target: { value: '可按需整理内容' } });
    fireEvent.click(screen.getByRole('button', { name: '补充卖点' }));
    fireEvent.change(screen.getByLabelText('卖点2特点'), { target: { value: '空白米白内页' } });
    fireEvent.change(screen.getByLabelText('卖点2价值'), { target: { value: '可书写和拼贴' } });
    fireEvent.change(screen.getByLabelText('背景 · AI 建议'), { target: { value: '简洁背景，保留商品颜色' } });
    fireEvent.change(screen.getByLabelText('本体尺寸是多少？'), { target: { value: '20×14cm' } });
    fireEvent.change(screen.getByLabelText('其他补充或修改方向'), { target: { value: '背景改成深蓝色' } });
    fireEvent.click(screen.getByRole('button', { name: '插入到输入框' }));
    const inserted = useDetailPageStore.getState().form.requirement;
    for (const text of ['需要清楚展示商品','A6活页本，可替换内芯','可按需整理内容','空白米白内页','可书写和拼贴','简洁背景，保留商品颜色','20×14cm','背景改成深蓝色']) {
      expect(inserted).toContain(text);
    }
    expect(screen.getByRole('textbox', { name: '主图要求' })).toHaveValue(inserted);
    expect(generateRequirementSuggestions).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('没有草稿项目时禁用 AI 帮写', async () => {
    renderPage();
    await waitFor(() => expect(useDetailPageStore.getState().isHydrating).toBe(false));
    expect(screen.getByRole('button', { name: 'AI 帮写' })).toBeDisabled();
  });

  it.each(['analyzing','plan_ready','generating','archived'])('%s 状态继续保护当前轮的设置和素材',async status=>{
    renderPage();await waitFor(()=>expect(useDetailPageStore.getState().isHydrating).toBe(false));
    act(()=>useDetailPageStore.setState({status,images:[{id:'image',category:'product',status:'ready',previewUrl:'a.png',name:'商品.png',error:null}]}));
    expect(screen.getByRole('textbox')).toBeDisabled();
    for(const name of ['目标平台','目标语言','尺寸比例','清晰度','生成数量','提示词模型','上传图片','工作区','AI 帮写','再次生成']){
      expect(screen.getByRole('button',{name,exact:true})).toBeDisabled();
    }
    expect(screen.queryByRole('button',{name:'删除 商品.png'})).not.toBeInTheDocument();
  });

  it.each(['uploading','attaching','failed','missing'] as const)('图片状态为 %s 时可编辑要求，全部就绪后才开放生成和帮写', async (imageStatus) => {
    renderPage();
    await waitFor(() => expect(useDetailPageStore.getState().isHydrating).toBe(false));
    const readyImage = {id:'ready',category:'product' as const,status:'ready' as const,previewUrl:'product.png',error:null};
    act(() => useDetailPageStore.setState({projectId:'empty',images:[readyImage,
      {...readyImage,id:'pending',status:imageStatus}],isUploading:['uploading','attaching'].includes(imageStatus)}));

    for (const name of ['默认','主图','详情图','目标平台','目标语言','尺寸比例','清晰度','生成数量','提示词模型']) {
      expect(screen.getByRole('button', {name,exact:true})).toBeEnabled();
    }
    fireEvent.click(screen.getByRole('button', {name:'主图',exact:true}));
    fireEvent.keyDown(screen.getByRole('button', {name:'清晰度'}), {key:'ArrowDown'});
    fireEvent.click(screen.getByText('2K 高清'));
    expect(useDetailPageStore.getState().form).toMatchObject({contentType:'main_image',quality:'2k'});

    const input = screen.getByRole('textbox', {name:'主图要求'});
    expect(input).toBeEnabled();
    fireEvent.change(input, {target:{value:'上传期间补充的风格和产品细节'}});
    expect(useDetailPageStore.getState().form.requirement).toBe('上传期间补充的风格和产品细节');
    if (['failed','missing'].includes(imageStatus)) expect(screen.getByRole('button', {name:'开始生成'})).toBeDisabled();
    else expect(screen.getByRole('button', {name:'开始生成'})).toBeEnabled();
    expect(screen.getByRole('button', {name:'AI 帮写'})).toBeDisabled();

    act(() => useDetailPageStore.setState({images:[readyImage],isUploading:false}));
    expect(input).toHaveValue('上传期间补充的风格和产品细节');
    expect(useDetailPageStore.getState().form).toMatchObject({contentType:'main_image',quality:'2k'});
    expect(screen.getByRole('button', {name:'开始生成'})).toBeEnabled();
    expect(screen.getByRole('button', {name:'AI 帮写'})).toBeEnabled();

    act(() => useDetailPageStore.setState({status:'analyzing'}));
    expect(input).toBeDisabled();
  });
});


describe('删除图片的等待反馈', () => {
  it.each(['success', 'rejected'])('删除 %s 时保持参数可编辑，结束后恢复图片操作', async outcome => {
    const draft = {id:'delete-project',version:1,content_type:'default' as const,platform:'taobao' as const,
      requirement:'',language:'zh-CN' as const,aspect_ratio:'1:1',quality:'1k' as const,image_count:14,status:'draft',
      images:[{id:'delete-image',category:'product' as const,workspace_path:'product.png',sort_order:0,
        status:'ready' as const,original_url:'product.png',thumbnail_url:null}]};
    useDetailPageStore.getState().reset();
    vi.mocked(listDetailProjects).mockResolvedValue({items:[],next_cursor:null});
    vi.mocked(createDetailProject).mockResolvedValue(draft);
    vi.mocked(getDetailProject).mockResolvedValue(draft);
    vi.mocked(getDetailCapabilities).mockResolvedValue({enabled:true,prompt_models:[{id:'kimi-k3',name:'Kimi K3',available:true,reason:null}],image_models:[]});
    vi.mocked(saveDetailSettings).mockImplementation(async (_id, version, form) => ({...draft,version:version+1,requirement:form.requirement,quality:form.quality}));
    let finish!: () => void;
    vi.mocked(removeDetailImage).mockImplementationOnce(() => new Promise((resolve,reject) => {
      finish = () => outcome === 'success' ? resolve({...draft,version:2,images:[]}) : reject(new ApiRequestError('FORBIDDEN','无权删除',403));
    }));
    const {unmount} = renderPage();
    await waitFor(() => expect(useDetailPageStore.getState().isHydrating).toBe(false));
    fireEvent.click(screen.getByRole('button',{name:'删除 product.png'}));
    await waitFor(() => expect(removeDetailImage).toHaveBeenCalled());
    expect(screen.queryByRole('button',{name:'删除 product.png'})).not.toBeInTheDocument();
    expect(screen.queryByRole('img',{name:'product.png'})).not.toBeInTheDocument();
    for (const name of ['默认','主图','详情图','目标平台','目标语言','尺寸比例','清晰度','生成数量','提示词模型']) {
      expect(screen.getByRole('button',{name,exact:true})).toBeEnabled();
    }
    for (const name of ['上传图片','工作区']) expect(screen.getByRole('button',{name,exact:true})).toBeEnabled();
    expect(screen.getByRole('button',{name:'开始生成'})).toBeDisabled();
    fireEvent.change(screen.getByRole('textbox'),{target:{value:'删除期间补充的要求'}});
    fireEvent.keyDown(screen.getByRole('button',{name:'清晰度'}),{key:'ArrowDown'});
    fireEvent.click(screen.getByText('2K 高清'));
    await act(async () => finish());
    await waitFor(() => expect(useDetailPageStore.getState().isMutating).toBe(false));
    expect(useDetailPageStore.getState().pendingDeleteIds).toEqual([]);
    expect(useDetailPageStore.getState().form).toMatchObject({requirement:'删除期间补充的要求',quality:'2k'});
    expect(screen.queryByRole('status',{name:'正在删除图片'})).not.toBeInTheDocument();
    expect(screen.getByRole('button',{name:'上传图片'})).toBeEnabled();
    if (outcome === 'rejected') {
      expect(screen.getByRole('alert')).toHaveTextContent('无权删除');
      expect(screen.getByRole('button',{name:'删除 product.png'})).toBeEnabled();
      expect(useDetailPageStore.getState().images).toHaveLength(1);
    } else {
      expect(screen.queryByRole('button',{name:'删除 product.png'})).not.toBeInTheDocument();
      expect(useDetailPageStore.getState().images).toHaveLength(0);
    }
    unmount();
  });
});


describe('删除结果未确认的页面恢复入口',()=>{
 it('超时后提供重新确认，文字可编辑，确认完成后恢复操作',async()=>{
  useDetailPageStore.getState().reset();localStorage.clear();
  const project={id:'unknown',version:1,content_type:'default' as const,platform:'taobao' as const,requirement:'',language:'zh-CN' as const,aspect_ratio:'1:1',quality:'1k' as const,image_count:14,status:'draft',
    images:[{id:'unknown-image',category:'product' as const,workspace_path:'unknown.png',sort_order:0,status:'ready' as const,original_url:'unknown.png',thumbnail_url:null}]};
  vi.mocked(createDetailProject).mockResolvedValue(project);
  vi.mocked(listDetailProjects).mockResolvedValue({items:[],next_cursor:null});
  vi.mocked(getDetailProject).mockResolvedValue(project);
  vi.mocked(removeDetailImage).mockRejectedValueOnce(new ApiRequestError('REQUEST_TIMEOUT','请求超时',undefined,undefined,'timeout'));
  vi.mocked(getDetailCapabilities).mockResolvedValue({enabled:true,prompt_models:[{id:'kimi-k3',name:'Kimi K3',available:true,reason:null}],image_models:[]});
  const {unmount}=renderPage();await waitFor(()=>expect(useDetailPageStore.getState().isHydrating).toBe(false));
  fireEvent.click(screen.getByRole('button',{name:'删除 unknown.png'}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'重新确认'})).toBeEnabled());
  expect(screen.queryByRole('img',{name:'unknown.png'})).not.toBeInTheDocument();
  expect(screen.getByRole('textbox')).toBeEnabled();
  expect(screen.getByRole('button',{name:'目标平台'})).toBeEnabled();
  expect(screen.getByRole('button',{name:'上传图片'})).toBeDisabled();
  fireEvent.change(screen.getByRole('textbox'),{target:{value:'确认期间的编辑'}});
  vi.mocked(getDetailProject).mockResolvedValueOnce({...project,version:2,images:[]});
  fireEvent.click(screen.getByRole('button',{name:'重新确认'}));
  await waitFor(()=>expect(screen.queryByRole('button',{name:'重新确认'})).not.toBeInTheDocument());
  expect(screen.getByRole('button',{name:'上传图片'})).toBeEnabled();
  expect(screen.getByRole('textbox')).toHaveValue('确认期间的编辑');
  unmount();
 });
});
