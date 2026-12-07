import { useEffect, useState } from 'react'
import PageHeader from '../components/PageHeader'
import StatCard from '../components/StatCard'
import {
  fetchExerciseHistory,
  fetchProgressSummary,
  type ApiExerciseEntry,
  type ProgressSummaryResponse,
} from '../api/progress'

const TITLE = 'Progress & Insights'
const SUBTITLE =
  'Track your results and see how your training changes over time.'

// 'YYYY-MM-DD' -> 'Nov 9', read as local time so it doesn't shift a day
function formatDate(iso: string) {
  return new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
  })
}

function formatDuration(totalMinutes: number) {
  if (totalMinutes < 60) return `${totalMinutes} min`
  return `${Math.round((totalMinutes / 60) * 10) / 10} hrs`
}

function plural(count: number, word: string) {
  return `${count} ${word}${count === 1 ? '' : 's'}`
}

function isAbort(err: unknown) {
  return err instanceof DOMException && err.name === 'AbortError'
}

function Progress() {
  const [summary, setSummary] =
    useState<ProgressSummaryResponse | null>(null)
  const [summaryError, setSummaryError] = useState<string | null>(null)

  const [selectedExercise, setSelectedExercise] = useState('')
  const [history, setHistory] = useState<ApiExerciseEntry[]>([])
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState<string | null>(null)

  // Summary: once, when the page opens
  useEffect(() => {
    const controller = new AbortController()

    fetchProgressSummary(controller.signal)
      .then((data) => {
        setSummary(data)
        if (data.exercises.length > 0) {
          setSelectedExercise(data.exercises[0].exercise_id)
        }
      })
      .catch((err) => {
        if (!isAbort(err)) setSummaryError(err.message)
      })

    return () => controller.abort()
  }, [])

  // History: whenever the selected exercise changes. Aborting the previous
  // request stops a slow response from overwriting a newer one.
  useEffect(() => {
    if (!selectedExercise) return

    const controller = new AbortController()
    setHistory([]) // don't show the previous exercise's numbers while loading
    setHistoryLoading(true)
    setHistoryError(null)

    fetchExerciseHistory(selectedExercise, controller.signal)
      .then(setHistory)
      .catch((err) => {
        if (!isAbort(err)) setHistoryError(err.message)
      })
      .finally(() => {
        if (!controller.signal.aborted) setHistoryLoading(false)
      })

    return () => controller.abort()
  }, [selectedExercise])

  if (summaryError || !summary) {
    return (
      <>
        <PageHeader title={TITLE} subtitle={SUBTITLE} />
        <div className="panel">
          <p>{summaryError ?? 'Loading your progress…'}</p>
        </div>
      </>
    )
  }

  const {
    weekly_activity: weeklyActivity,
    weekly_goal: weeklyGoal,
    weekly_completed: weeklyCompleted,
    current_streak: streak,
    achievements,
    exercises,
  } = summary

  const goalPercent =
    weeklyGoal > 0 ? Math.min(weeklyCompleted / weeklyGoal, 1) * 100 : 0
  const goalReached = weeklyGoal > 0 && weeklyCompleted >= weeklyGoal

  const maxMinutes = Math.max(...weeklyActivity.map((d) => d.minutes), 1)

  // Chart math: spread any number of points across the same width
  const weights = history.map((entry) => entry.weight)
  const maxWeight = weights.length ? Math.max(...weights) : 0
  const minWeight = weights.length ? Math.min(...weights) : 0
  const weightRange = Math.max(maxWeight - minWeight, 1)
  const step = history.length > 1 ? 520 / (history.length - 1) : 0

  const points = history.map((entry, index) => ({
    key: entry.date,
    x: 40 + index * step,
    y: 180 - ((entry.weight - minWeight) / weightRange) * 130,
  }))

  const selectedName =
    exercises.find((e) => e.exercise_id === selectedExercise)?.name ?? ''

  const first = history[0]
  const latest = history[history.length - 1]
  const weightIncrease =
    first && latest ? Math.round((latest.weight - first.weight) * 10) / 10 : 0

  return (
    <>
      <PageHeader title={TITLE} subtitle={SUBTITLE} />

      {/* workout summary */}
      <section className="stats-grid">
        <StatCard
          label="Workouts completed"
          value={String(summary.workouts_completed)}
        />
        <StatCard label="Workout streak" value={plural(streak, 'workout')} />
        <StatCard
          label="Est. workout time"
          value={formatDuration(summary.total_minutes)}
        />
        <StatCard
          label="Weekly goal"
          value={`${weeklyCompleted} / ${weeklyGoal}`}
        />
      </section>

      {/* weekly consistency */}
      <section className="progress-grid">
        <div className="panel">
          <h2>Weekly Workout Activity</h2>
          <p>Your workout activity this week.</p>

          <div className="weekly-chart">
            {weeklyActivity.map((day) => (
              <div className="weekly-chart-column" key={day.date}>
                <span className="weekly-minutes">
                  {day.minutes > 0 ? `${day.minutes}m` : ''}
                </span>

                <div className="weekly-bar-container">
                  <div
                    className={`weekly-bar ${day.completed ? 'completed' : ''}`}
                    style={{ height: `${(day.minutes / maxMinutes) * 100}%` }}
                  />
                </div>

                <span className="weekly-day">{day.day}</span>
              </div>
            ))}
          </div>

          <p className="insight">
            {weeklyCompleted === 0
              ? 'No workouts completed yet this week.'
              : `You completed ${plural(weeklyCompleted, 'workout')} this week!`}
          </p>
        </div>

        <div className="panel">
          <h2>Consistency</h2>
          <p>Your weekly workout schedule.</p>

          <div className="consistency-streak">
            <strong>{plural(streak, 'Workout')} Streak</strong>
            <span>
              {streak > 0 ? 'Keep showing up!' : 'Complete your next workout to start a streak.'}
            </span>
          </div>

          <div className="consistency-calendar">
            {weeklyActivity.map((day) => (
              <div className="consistency-day" key={day.date}>
                <span>{day.day}</span>
                <div
                  className={`consistency-circle ${day.completed ? 'completed' : ''}`}
                  title={
                    day.completed
                      ? 'Completed'
                      : day.scheduled
                        ? 'Scheduled'
                        : 'Rest day'
                  }
                >
                  {day.completed ? '✓' : day.scheduled ? '–' : ''}
                </div>
              </div>
            ))}
          </div>

          <div className="weekly-goal">
            <div className="goal-heading">
              <span>Weekly Goal</span>
              <strong>
                {weeklyCompleted} / {weeklyGoal} workouts
              </strong>
            </div>

            <div className="goal-progress">
              <div
                className="goal-progress-fill"
                style={{ width: `${goalPercent}%` }}
              />
            </div>

            <small>
              {weeklyGoal === 0
                ? 'Set up your profile and plan to get a weekly goal.'
                : goalReached
                  ? 'Great job! You reached your weekly workout goal.'
                  : `${plural(weeklyGoal - weeklyCompleted, 'more workout')} to hit your goal.`}
            </small>
          </div>
        </div>
      </section>

      {/* exercise progress */}
      <section className="panel exercise-performance">
        <div className="performance-header">
          <div>
            <h2>Exercise Performance</h2>
            <p>Track your strength improvements over time.</p>
          </div>

          {exercises.length > 0 && (
            <select
              value={selectedExercise}
              onChange={(event) => setSelectedExercise(event.target.value)}
              aria-label="Select exercise"
            >
              {exercises.map((exercise) => (
                <option key={exercise.exercise_id} value={exercise.exercise_id}>
                  {exercise.name}
                </option>
              ))}
            </select>
          )}
        </div>

        {exercises.length === 0 ? (
          <p>Complete a workout with weights to start tracking your lifts.</p>
        ) : historyError ? (
          <p>{historyError}</p>
        ) : historyLoading && history.length === 0 ? (
          <p>Loading history…</p>
        ) : !latest ? (
          <p>No history for this exercise yet.</p>
        ) : (
          <>
            <div className="performance-summary">
              <div>
                <span>Current Weight</span>
                <strong>{latest.weight} lb</strong>
              </div>

              <div>
                <span>Current Reps</span>
                <strong>{latest.reps}</strong>
              </div>

              <div>
                <span>Weight Increase</span>
                <strong className={weightIncrease >= 0 ? 'positive' : ''}>
                  {weightIncrease >= 0 ? '+' : ''}
                  {weightIncrease} lb
                </strong>
              </div>
            </div>

            <h3 className="chart-subtitle">Weight Lifted Over Time</h3>

            <div className="fake-chart performance-chart">
              <div className="grid-line line-1" />
              <div className="grid-line line-2" />
              <div className="grid-line line-3" />

              <svg
                viewBox="0 0 600 220"
                preserveAspectRatio="none"
                role="img"
                aria-label={`Weight history for ${selectedName}`}
              >
                <polyline
                  points={points.map((p) => `${p.x},${p.y}`).join(' ')}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="5"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />

                {points.map((p) => (
                  <circle key={p.key} cx={p.x} cy={p.y} r="6" fill="#f2b827" />
                ))}
              </svg>
            </div>

            <div className="performance-dates">
              {history.map((entry) => (
                <span key={entry.date}>{formatDate(entry.date)}</span>
              ))}
            </div>

            <h3 className="chart-subtitle">Workout History</h3>

            <div className="performance-table">
              <div className="performance-table-row table-heading">
                <span>Date</span>
                <span>Weight</span>
                <span>Reps</span>
              </div>

              {history.map((entry) => (
                <div className="performance-table-row" key={entry.date}>
                  <span>{formatDate(entry.date)}</span>
                  <span>{entry.weight} lb</span>
                  <span>{entry.reps}</span>
                </div>
              ))}
            </div>
          </>
        )}
      </section>

      {/* achievements */}
      <section className="panel achievements-panel">
        <h2>Milestone Achievements</h2>
        <p>Celebrate your fitness accomplishments.</p>

        <div className="achievement-grid">
          {achievements.map((achievement) => (
            <div className="achievement-card" key={achievement.id}>
              <span className="achievement-icon">{achievement.icon}</span>
              <strong>{achievement.title}</strong>
              <small>{achievement.description}</small>
              <span
                className={
                  achievement.earned ? 'achievement-earned' : 'achievement-locked'
                }
              >
                {achievement.earned ? 'Earned' : 'In Progress'}
              </span>
            </div>
          ))}
        </div>
      </section>
    </>
  )
}

export default Progress