export type QuestionType = 'official' | 'ai_generated';
export type AIStatus = 'pending' | 'approved' | 'rejected';
export type LinkStatus = 'verified' | 'needs_review' | 'unlinked';

export interface AnswerOption {
  id: number;
  text: string;
  order: number;
  is_correct?: boolean; // Only present in result view
}

export interface QuestionImage {
  id: number;
  image: string;
  caption: string;
  is_main: boolean;
  order: number;
}

export interface RuleReferences {
  points?: string[];
  signs?: string[];
  markings?: string[];
}

export interface Question {
  id: number;
  text: string;
  section_id?: number;
  section_title?: string;
  section_number?: number;
  question_type: QuestionType;
  difficulty: number;
  answers: AnswerOption[];
  images?: QuestionImage[];
  explanation?: string; // Only present in result view
  rule_points_numbers?: string[];
  rule_references?: RuleReferences;
  link_status?: LinkStatus;
  link_note?: string;
  related_points?: { id: number; number: string; text: string }[];
}
