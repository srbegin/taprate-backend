"""
Default surveys a business starts with, so Cleanpulse never opens on a blank
builder. Used when a placard is claimed onto a new location (and by the
session-5 onboarding).
"""
from .models import IssueOption, Question, Survey
from .products import CLEANPULSE

RESTROOM_SURVEY = {
    'name': 'Restroom Check',
    'questions': [
        {'question': 'How clean is this restroom?', 'scale_type': 'stars'},
        {'question': 'Anything need attention?', 'question_type': 'issues',
         'options': ['Out of toilet paper', 'Out of soap', 'Out of paper towels',
                     'Needs cleaning', 'Trash is full']},
    ],
}


def default_survey_for(org, product):
    """
    The survey a newly created location should use: the org's oldest survey for
    this product, or — for Cleanpulse — a fresh "Restroom Check".
    """
    existing = Survey.objects.filter(organization=org, product=product).order_by('created_at').first()
    if existing or product != CLEANPULSE:
        return existing

    survey = Survey.objects.create(
        organization=org,
        product=product,
        name=RESTROOM_SURVEY['name'],
        alert_threshold=org.default_alert_threshold,
    )
    for position, spec in enumerate(RESTROOM_SURVEY['questions']):
        question = Question.objects.create(
            organization=org,
            survey=survey,
            position=position,
            question=spec['question'],
            question_type=spec.get('question_type', 'rating'),
            scale_type=spec.get('scale_type', 'numbers'),
        )
        for i, label in enumerate(spec.get('options', [])):
            IssueOption.objects.create(question=question, label=label, position=i)
    return survey
