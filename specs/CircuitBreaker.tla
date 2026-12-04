--------------------------- MODULE CircuitBreaker ---------------------------
(*
 * Leslie Lamport TLA+ formal specification of claude-provider-hub CircuitBreaker.
 * Models explicit CLOSED / OPEN / HALF_OPEN_READY / HALF_OPEN_PROBING states
 * under concurrent requests and proves Safety Invariants against:
 *   B1: Half-open thundering herd (multiple concurrent probes after cooldown)
 *   B2: Failed half-open RETRYABLE probe failing to re-open breaker immediately
 *   B3: Non-retryable 4xx client errors poisoning breaker state
 *)
EXTENDS Naturals

CONSTANTS
    FailureThreshold,   \* e.g. 3
    MaxProbes           \* Max concurrent workers (e.g. 2)

VARIABLES
    state,              \* "CLOSED" | "OPEN" | "HALF_OPEN_READY" | "HALF_OPEN_PROBING"
    consecutive,        \* 0..FailureThreshold
    backoffStep,        \* 0..4
    inFlightProbes      \* 0..MaxProbes (number of active half-open probe requests)

vars == <<state, consecutive, backoffStep, inFlightProbes>>

TypeOK ==
    /\ state \in {"CLOSED", "OPEN", "HALF_OPEN_READY", "HALF_OPEN_PROBING"}
    /\ consecutive \in 0..FailureThreshold
    /\ backoffStep \in 0..4
    /\ inFlightProbes \in 0..MaxProbes

Init ==
    /\ state = "CLOSED"
    /\ consecutive = 0
    /\ backoffStep = 0
    /\ inFlightProbes = 0

(* Cooldown timer expires: OPEN -> HALF_OPEN_READY *)
CooldownExpires ==
    /\ state = "OPEN"
    /\ state' = "HALF_OPEN_READY"
    /\ UNCHANGED <<consecutive, backoffStep, inFlightProbes>>

(* Single worker acquires half-open probe lease atomically under lock *)
AcquireHalfOpenProbe ==
    /\ state = "HALF_OPEN_READY"
    /\ inFlightProbes = 0
    /\ state' = "HALF_OPEN_PROBING"
    /\ inFlightProbes' = 1
    /\ UNCHANGED <<consecutive, backoffStep>>

(* Probe lease expires without response (crash/timeout recovery) *)
ProbeLeaseExpires ==
    /\ state = "HALF_OPEN_PROBING"
    /\ inFlightProbes = 1
    /\ state' = "HALF_OPEN_READY"
    /\ inFlightProbes' = 0
    /\ UNCHANGED <<consecutive, backoffStep>>

(* Success in CLOSED or HALF_OPEN_PROBING resets breaker to CLOSED *)
RecordSuccess ==
    /\ state \in {"CLOSED", "HALF_OPEN_PROBING"}
    /\ state' = "CLOSED"
    /\ consecutive' = 0
    /\ backoffStep' = 0
    /\ inFlightProbes' = 0

(* NON_RETRYABLE (client 4xx) is strictly ignored in all states *)
RecordNonRetryable ==
    /\ UNCHANGED vars

(* QUOTA_EXHAUSTED or AUTH_ERROR immediately trips OPEN *)
RecordImmediateTrip ==
    /\ state \in {"CLOSED", "HALF_OPEN_PROBING"}
    /\ state' = "OPEN"
    /\ consecutive' = IF consecutive < FailureThreshold THEN consecutive + 1 ELSE FailureThreshold
    /\ backoffStep' = IF backoffStep < 4 THEN backoffStep + 1 ELSE 4
    /\ inFlightProbes' = 0

(* RETRYABLE failure:
 * - In HALF_OPEN_PROBING: IMMEDIATELY re-opens OPEN (fixes B2!)
 * - In CLOSED: increments consecutive, trips OPEN iff >= FailureThreshold
 *)
RecordRetryableFailure ==
    \/ /\ state = "HALF_OPEN_PROBING"
       /\ state' = "OPEN"
       /\ consecutive' = IF consecutive < FailureThreshold THEN consecutive + 1 ELSE FailureThreshold
       /\ backoffStep' = IF backoffStep < 4 THEN backoffStep + 1 ELSE 4
       /\ inFlightProbes' = 0
    \/ /\ state = "CLOSED"
       /\ LET nextCons == consecutive + 1
          IN IF nextCons >= FailureThreshold
             THEN /\ state' = "OPEN"
                  /\ consecutive' = FailureThreshold
                  /\ backoffStep' = IF backoffStep < 4 THEN backoffStep + 1 ELSE 4
                  /\ inFlightProbes' = 0
             ELSE /\ state' = "CLOSED"
                  /\ consecutive' = nextCons
                  /\ UNCHANGED <<backoffStep, inFlightProbes>>

Next ==
    \/ CooldownExpires
    \/ AcquireHalfOpenProbe
    \/ ProbeLeaseExpires
    \/ RecordSuccess
    \/ RecordNonRetryable
    \/ RecordImmediateTrip
    \/ RecordRetryableFailure

Spec == Init /\ [][Next]_vars

(* --- SAFETY INVARIANTS --- *)

(* Inv1: At most ONE half-open probe is ever in flight (prevents B1 thundering herd) *)
AtMostOneHalfOpenProbe ==
    inFlightProbes <= 1

(* Inv2: inFlightProbes = 1 iff state = HALF_OPEN_PROBING *)
ProbeStateConsistent ==
    (inFlightProbes = 1) <=> (state = "HALF_OPEN_PROBING")

(* Inv3: While CLOSED, consecutive failures are strictly below threshold *)
ClosedBelowThreshold ==
    (state = "CLOSED") => (consecutive < FailureThreshold)

(* Inv4: While OPEN, backoffStep is at least 1 *)
OpenHasBackoff ==
    (state = "OPEN") => (backoffStep >= 1)

=============================================================================
