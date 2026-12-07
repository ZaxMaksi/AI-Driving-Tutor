import { Question } from './question';

export interface AITutorStatus {
  provider: 'gemini' | 'mock';
  is_mock: boolean;
  model_name: string;
  embedding_model: string;
  indexed_chunks_count: number;
  daily_generations_used: number;
  daily_generations_limit: number;
}

export interface GenerateQuestionPayload {
  section_id: number;
}

export interface ExplainMistakePayload {
  question_id: number;
  selected_option_id: number;
  session_id?: number;
}

export interface ExplainMistakeResponse {
  explanation: string;
  citations?: string[];
  sufficient_context?: boolean;
  link_status?: string;
  is_mock?: boolean;
  provider?: string;
  model_name?: string;
}

export interface ConsultationPayload {
  query: string;
  section_id?: number | null;
}

export interface ConsultationResponse {
  answer: string;
  citations?: string[];
  sufficient_context?: boolean;
  retrieval_reason?: string;
  is_mock?: boolean;
  provider?: string;
  model_name?: string;
}

export interface GeneratedQuestionAnswerPayload {
  selected_option_id: number;
}

export interface GeneratedQuestionAnswerResponse {
  question_id: number;
  selected_option_id: number;
  is_correct: boolean;
  correct_option_id: number | null;
  correct_option_text: string;
  explanation: string;
  rule_points_numbers: string[];
  ai_status: 'pending' | 'approved' | 'rejected';
}

export interface AIGenerationLogItem {
  id: number;
  request_type: 'question_generation' | 'explanation' | 'consultation';
  request_type_display: string;
  status?: string;
  status_display?: string;
  provider?: string;
  is_mock?: boolean;
  model_name: string;
  prompt_tokens?: number;
  completion_tokens?: number;
  duration_ms?: number;
  user_query?: string;
  response_text: string;
  is_successful: boolean;
  created_at: string;
}

export type GeneratedQuestionResponse = Question & {
  ai_status?: 'pending' | 'approved' | 'rejected';
  is_mock?: boolean;
  provider?: string;
  model_name?: string;
};
