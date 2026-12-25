export type Stop = { id: string; name: string; lat?: number | null; lon?: number | null }
export type JourneyType = 'direct' | 'ride_walk' | 'transfer'
export type StopSuggestion = Stop & { score?: number }
export type LiveVehicle = {
  vehicle_id?: string; registration?: string | null; latitude?: number | null; longitude?: number | null
  bearing?: number | null; gps_timestamp?: string | null; gps_age_seconds?: number | null
  current_stop_id?: string | null; current_stop_sequence?: number | null
  next_stop_name?: string | null
  next_stop_eta_unit?: 'minutes' | 'seconds' | 'timestamp' | null
  next_stop_eta_at?: string | null
  next_stop_eta_calibration?: { status?: string; unit?: string | null; sample_size?: number; reason?: string }
  live_label?: 'LIVE_VERIFIED' | 'LIVE_ROUTE' | 'SCHEDULED'
  remaining_variant_count?: number
  variant_confidence?: string | null
  downstream_guarantees?: DownstreamGuarantee[]
  reclaim_trip_identity?: { local_trip_id?: string; source_trip_id?: string; gps_age_seconds?: number; evidence_label?: string; evidence_status?: string }
  distance_to_boarding_m?: number
  distance_to_stop_m?: number
  stops_away?: number
  service_class?: string
  direction_status?: 'approaching' | 'already_passed' | 'direction_unverified'
  estimate_minutes_from_timetable?: number; estimate_basis?: string; estimated_not_live?: boolean
  source?: string
  local_route_id?: string | null
  trip_mapping?: string
  trip_id_mapping?: 'VERIFIED' | 'UNMATCHED'
  boarding_eta_seconds?: number; boarding_eta_unit?: 'seconds' | 'seconds_provisional'; boarding_eta_source_unit?: string | null
  verification_level?: 'trip' | 'route_level'
}
export type DownstreamGuarantee = {
  boarding_stop?: string; target_stop?: string; display_target?: string
  guarantee?: 'serves_all_matching_variants' | 'serves_some_matching_variants' | 'does_not_serve_target' | 'unknown'
  remaining_variant_count?: number; serving_variant_count?: number; claim_allowed?: boolean
  nonserving_variants?: Array<{ route_id?: string; route_label?: string; long_name?: string; end_stop?: string }>
  variants?: Array<{ route_label?: string; long_name?: string; end_stop?: string; serves_target_after_boarding?: boolean; stops_from_boarding_to_target?: number | null }>
}
export type LiveArrival = {
  stop_id?: string; predicted_arrival?: string; timestamp?: string; age_seconds?: number
  prediction_age_seconds?: number; route_id?: string | null; route_name?: string | null; vehicle_id?: string | null; registration?: string | null
  delay_seconds?: number | null; trip_id_mapping?: string; prediction_usable?: boolean
  eta_value?: number; eta_unit?: 'minutes' | 'seconds' | 'timestamp' | 'seconds_provisional' | null; eta_unit_evidence?: { status?: string; sample?: string }; verification_level?: 'trip' | 'route_level'
  eta_calibration?: { status?: string; unit?: string | null; sample_size?: number }
  live_route_id?: string; route_mapping?: { confidence?: string; local_route_id?: string; live_route_id?: string; live_origin_stop_id?: string; stop_sequence?: Array<{ local_stop_id?: string; live_stop_id?: string }> }; source?: string
  towards?: string; trip_status?: string; feed_age_seconds?: number; direction_status?: string
  journey_check?: { status?: string; message?: string; reject_reason?: string | null; direction_relation?: string; options?: Array<{ journey_type?: JourneyType; first_route_id?: string; first_route_name?: string; interchange?: string; alight_stop?: string; walking_distance_m?: number; walking_minutes?: number; routes?: string[]; route_names?: string[]; destination?: string; transfers?: number; connection_guaranteed?: boolean }> }
}
export type JourneyOption = {
  previous_live_match_at?: string
  route_id?: string; route_name?: string; journey_type?: JourneyType; interchange?: string; alight_stop?: string; transfers: number; origin: Stop; destination: Stop
  walking_distance_m?: number; walking_minutes?: number
  final_walk?: { from_stop: Stop; to_stop: Stop; distance_m: number; walk_seconds: number; walk_minutes: number; straight_line_estimate: boolean; pedestrian_path_verified: boolean; label: string }
  stop_sequence?: Stop[]; scheduled?: {
    departure_time?: string; arrival_time?: string; duration_seconds?: number | null
    service_date?: string; departure_at?: string; arrival_at?: string; arrives_tomorrow?: boolean
  }
  guidance?: { arrives_tomorrow?: boolean; last_bus_of_day?: boolean; last_bus_warning?: string | null }
  live_first_leg?: { route_id?: string; route_name?: string; vehicle_id?: string; registration?: string | null; gps_timestamp?: string; distance_to_origin_m?: number | null; boarding_eta_seconds?: number | null; boarding_eta_unit?: 'seconds' | 'seconds_provisional' | null; boarding_eta_source_unit?: string | null; trip_identity?: string; direction_basis?: string; direction_towards?: string | null; estimated_transfer_arrival_at?: string; estimate_basis?: string; next_buses?: Array<{ vehicle_id?: string; registration?: string | null; boarding_eta_seconds?: number | null }> }
  downstream_guarantees?: DownstreamGuarantee[]
  journey_estimate?: { first_leg_arrival_at?: string; first_leg_basis?: string; continuation_departure_at?: string; connection_guaranteed?: boolean }
  legs?: Array<{ route_id: string; route_name: string; trip_id?: string; origin: Stop; destination: Stop; scheduled?: { departure_time?: string; arrival_time?: string; departure_at?: string; arrival_at?: string; duration_seconds?: number | null; service_date?: string; arrives_tomorrow?: boolean }; guidance?: { last_bus_of_day?: boolean; last_bus_warning?: string | null }; stop_sequence?: Stop[]; classification?: string; live_identity_verified?: boolean; route_identity_verified?: boolean; downstream_guarantees?: DownstreamGuarantee[]; transfer_after?: { type?: 'walk' | 'same_stop_group'; from_stop_id?: string; to_stop_id?: string; from_stop_name?: string; to_stop_name?: string; distance_m?: number; walk_minutes?: number; walk_label?: string | null; wait_seconds?: number; minimum_change_seconds?: number; hub_score?: number; hub_score_basis?: string; next_bus_if_missed_minutes?: number | null; next_bus_if_missed_route_id?: string; next_bus_if_missed_route_name?: string; next_bus_if_missed_stop_id?: string; next_bus_if_missed_stop_name?: string; next_bus_if_missed_status?: string; first_leg_arrival_basis?: string; connection_guaranteed?: boolean } | null; live?: { status?: string; classification?: string; downstream_guarantees?: DownstreamGuarantee[]; vehicles?: LiveVehicle[]; arrivals?: LiveArrival[]; estimated_transfer_arrival_at?: string; estimate_minutes_from_next_stop?: number; estimate_basis?: string } }>
  classification?: 'live' | 'route_level_live' | 'partially_live' | 'scheduled' | 'unavailable'; live?: { status?: string; classification?: string; source?: string; connection_guaranteed?: boolean; vehicles?: LiveVehicle[]; arrivals?: LiveArrival[]; route_mapping?: { confidence?: string; local_route_id?: string; live_route_id?: string } }
}
export type JourneyResult = {
  live_matching_partial?: boolean
  classification?: string; options: JourneyOption[]; origin?: string; destination?: string; via_stop?: string | null; via_status?: string
  live_stop_board?: ArrivalResult
  client_fallback?: 'checking_live' | 'scheduled_after_live_timeout'
  nearby_live?: NearbyLiveResult & { buses?: Array<NonNullable<NearbyLiveResult['buses']>[number] & { matching_journey_routes?: string[]; direction_matched_to_gtfs?: boolean }> }
  note?: string; retrieved_at?: string; timezone?: string; service_date?: string; calendar_note?: string
  search_completeness?: string
  candidate_limits?: { direct_truncated?: boolean; one_transfer_truncated?: boolean; two_transfer_truncated?: boolean; returned_results_truncated?: boolean; note?: string; [key: string]: unknown }
}
export type ArrivalResult = {
  stop?: Stop; classification?: 'live' | 'route_level_live' | 'unavailable'; status?: string; retrieved_at?: string
  search_completeness?: string
  feed_age_seconds?: number | null; source_feed_version?: string | null
  feed_timestamp?: string | null; error?: string | null; arrivals?: LiveArrival[]
  unverified_prediction_count?: number
  nearby_vehicles?: Array<LiveVehicle & { route_id?: string | null; route_name?: string | null; from_name?: string | null; to_name?: string | null; next_stop_name?: string | null; next_stop_eta_value?: number | null; next_stop_eta_unit?: string | null; is_halted?: boolean | null; distance_to_stop_m?: number; matching_journey_routes?: string[]; direction_matched_to_gtfs?: boolean; estimate_minutes_from_timetable?: number; estimate_basis?: string; estimated_not_live?: boolean; journey_check?: { status?: string; message?: string; reject_reason?: string | null; direction_relation?: string; options?: Array<{ journey_type?: JourneyType; interchange?: string; alight_stop?: string; walking_distance_m?: number; walking_minutes?: number; routes?: string[]; destination?: string; transfers?: number }> } }>
  nearby_status?: string; nearby_error?: string | null; nearby_retrieved_at?: string | null; nearby_radius_m?: number
  nearby_radius_widened?: { from_m: number; to_m: number; message: string }
  upcoming_scheduled_departures?: Array<{ route_id?: string; route_number?: string; direction_from?: string; direction_to?: string; scheduled_arrival_at_stop?: string; scheduled_departure_at_stop?: string; service_date?: string }>
}
export type NearbyLiveResult = {
  status?: string; buses?: Array<LiveVehicle & { route_id?: string | null; route_name?: string | null; from_name?: string | null; to_name?: string | null; next_stop_id?: string | null; next_stop_name?: string | null; next_stop_eta_value?: number | null; next_stop_eta_unit?: string | null; is_halted?: boolean | null; distance_to_stop_m?: number; matching_journey_routes?: string[]; direction_matched_to_gtfs?: boolean; service_class?: string; direction_status?: 'approaching' | 'already_passed' | 'direction_unverified'; route_mapping_confidence?: string; route_mapping_reason?: string; next_stop_direction_verified?: boolean; variant_match?: { remaining_candidates?: Array<{ short_name?: string; route_id?: string; direction_id?: string | null; ordered_stop_names?: string[] }>; confidence?: string }; journey_check?: { status?: string; message?: string; reject_reason?: string | null; candidate_variants?: Array<{ route_id?: string; route_label?: string; direction_id?: string | null; pattern_start?: string | null; pattern_end?: string | null }>; options?: Array<{ journey_type?: JourneyType; interchange?: string; alight_stop?: string; walking_distance_m?: number; walking_minutes?: number; routes?: string[]; destination?: string; transfers?: number }> }; source?: string; local_route_id?: string | null; trip_mapping?: string; estimate_minutes_from_timetable?: number; estimate_basis?: string; estimated_not_live?: boolean }>
  error?: string | null; retrieved_at?: string | null; search_radius_m?: number; radius_m?: number; radius_widened?: { from_m: number; to_m: number; message: string }; stop?: Stop
  empty_message?: string; passed_buses_hidden_count?: number
}
export type AgentStatus = { available: boolean; model: string; mode: string; reason?: string | null }
export type ChatMessage = { role: 'user' | 'assistant'; content: string }
export type AgentResponse = { status?: string; mode?: string; reason?: string; answer?: string; journeys?: JourneyOption[]; tool_results?: Array<{ tool?: string; result?: { status?: string; data?: any; [key: string]: any } }> }
