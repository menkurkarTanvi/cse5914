import { API_URL, authHeaders } from './client'

export type ApiDayActivity = {
  day: string // 'Mon' ... 'Sun'
  date: string // YYYY-MM-DD
  minutes: number // estimated from logged sets
  scheduled: boolean // a workout was planned that day
  completed: boolean
}

export type ApiAchievement = {
  id: string
  icon: string
  title: string
  description: string
  earned: boolean
}

export type ApiExerciseOption = {
  exercise_id: string
  name: string
}

export type ProgressSummaryResponse = {
  workouts_completed: number
  current_streak: number // scheduled workouts completed in a row
  total_minutes: number // estimated
  weekly_goal: number
  weekly_completed: number
  weekly_activity: ApiDayActivity[]
  achievements: ApiAchievement[]
  exercises: ApiExerciseOption[] // most recently trained first
}

export type ApiExerciseEntry = {
  date: string // YYYY-MM-DD
  weight: number // lb
  reps: number
}

// The user's local date, so "this week" matches their calendar
function localToday(): string {
  const now = new Date()
  const month = String(now.getMonth() + 1).padStart(2, '0')
  const day = String(now.getDate()).padStart(2, '0')
  return `${now.getFullYear()}-${month}-${day}`
}

export async function fetchProgressSummary(
  signal?: AbortSignal,
): Promise<ProgressSummaryResponse> {
  const response = await fetch(
    `${API_URL}/progress?today=${localToday()}`,
    { headers: authHeaders(), signal },
  )

  if (!response.ok) {
    throw new Error(`Could not load your progress (${response.status}).`)
  }

  return response.json()
}

export async function fetchExerciseHistory(
  exerciseId: string,
  signal?: AbortSignal,
): Promise<ApiExerciseEntry[]> {
  const response = await fetch(
    `${API_URL}/progress/exercises/${encodeURIComponent(exerciseId)}/history`,
    { headers: authHeaders(), signal },
  )

  if (!response.ok) {
    throw new Error(`Could not load exercise history (${response.status}).`)
  }

  return response.json()
}