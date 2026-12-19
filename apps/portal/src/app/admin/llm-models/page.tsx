// admin · 기능별 LLM 모델 선택. 컨텐츠 생성·뉴스 브리핑을 서비스별로 묶어 보여준다.
import { headers } from "next/headers";
import { API_BASE } from "@/lib/env";
import { saveModels } from "./actions";
import { ModelForm, type CustomModelRule, type EffortOption, type FeatureRow, type ModelOption, type ServiceGroup } from "./ModelForm";

export const dynamic = "force-dynamic";
export const runtime = "edge";

async function fetchConfig(): Promise<{ default_model: string; models: ModelOption[]; efforts: EffortOption[]; services: ServiceGroup[]; custom_model: CustomModelRule; features: FeatureRow[] }> {
  const cookie = (await headers()).get("cookie") ?? "";
  const res = await fetch(`${API_BASE}/api/admin/llm-models`, { headers: { cookie }, cache: "no-store" });
  if (!res.ok) throw new Error(`llm-models ${res.status}`);
  return res.json();
}

export default async function LlmModelsPage() {
  const { default_model, models, efforts, services, custom_model, features } = await fetchConfig();
  // 저장 후 서버 값이 바뀌면 폼을 리마운트해 useState 초기값을 다시 잡는다.
  const signature = features.map((f) => `${f.key}=${f.model}/${f.effort ?? ""}`).join("|");
  return (
    <main>
      <h1 className="text-xl font-semibold">LLM 모델</h1>
      <p className="mt-2 text-sm text-popory-muted">
        기능마다 쓸 모델을 고릅니다. 기본값은 대개 <code className="font-mono text-xs">{default_model}</code> 이고
        기능별로 다를 수 있어 목록에 <strong>(기본값)</strong> 으로 표시됩니다.
        워커는 작업을 집을 때마다 이 설정을 다시 읽습니다 — 저장하면 <strong>다음 작업부터</strong> 적용됩니다.
      </p>
      <p className="mt-1 text-sm text-popory-muted">
        호출은 맥미니의 claude CLI 를 거치므로 <strong>Claude 플랜에 포함된 모델만</strong> 실제로 돕니다.
        플랜에 없는 모델을 고르면 그 기능이 생성 단계에서 실패합니다(로그의 <code className="font-mono text-xs">claude CLI exit 1</code>).
      </p>
      <p className="mt-1 text-sm text-popory-muted">
        새 모델이 나왔는데 목록에 없으면 <strong>직접 입력</strong> 을 골라 모델 id 를 그대로 적으면 됩니다 —
        배포를 기다릴 필요가 없습니다. 실재하지 않는 id 도 저장은 되니, 저장 후 해당 기능을 한 번 돌려 확인하세요.
      </p>
      <p className="mt-1 text-sm text-popory-muted">
        <strong>노력</strong> 은 claude CLI 의 <code className="font-mono text-xs">--effort</code> 로 넘어갑니다.
        높을수록 깊게 생각하지만 호출이 길어지고 사용량을 더 씁니다. <strong>기본</strong> 이면 옵션을 넘기지 않습니다.
        Gemini 모델에는 적용되지 않습니다.
      </p>
      <ModelForm
        key={signature}
        features={features}
        models={models}
        efforts={efforts}
        services={services}
        customModel={custom_model}
        action={saveModels}
      />
    </main>
  );
}
