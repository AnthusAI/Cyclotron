Feature: A reconcile says truthfully what it did for the jobs queued behind
  After an operator reconciles a wedged job the run's next job should start at once.
  The operator is told which of three things happened, never a bare "none waiting"
  when a job is in fact queued or already running.

  Scenario: The next queued job is woken
    Given a run whose first job is wedged with a second job queued behind it
    When the operator reconciles the wedged job and asks to wake the next one
    Then the second job is woken
    And the operator is told it was woken

  Scenario: The next job was already started by another worker
    Given a run whose first job is wedged with a second job queued behind it
    When the operator reconciles the wedged job and a worker starts the second job first
    Then nothing is woken
    And the operator is told the second job is already running

  Scenario: Nothing is queued behind the job
    Given a run whose only job is wedged
    When the operator reconciles the wedged job and asks to wake the next one
    Then nothing is woken
    And the operator is told nothing is queued
