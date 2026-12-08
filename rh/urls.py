from django.urls import path
from . import views

app_name = 'rh'

urlpatterns = [
    path('employees/', views.employee_list, name='list'),
    path('employees/create/', views.employee_create, name='create'),
    path('employees/<int:employee_id>/', views.employee_detail, name='detail'),
    path('employees/<int:employee_id>/update/', views.employee_update, name='update'),
    path('employees/<int:employee_id>/delete/', views.employee_delete, name='delete'),
    path('attendances/', views.attendance_list, name='attendance_list'),
    path('attendances/create/', views.attendance_create, name='attendance_create'),
    path('attendances/bulk/', views.attendance_bulk, name='attendance_bulk'),
    path('payroll/', views.payroll_dashboard, name='payroll_dashboard'),
    path('payroll/configurations/', views.pay_configuration_list, name='pay_configuration_list'),
    path('payroll/configurations/create/', views.pay_configuration_create, name='pay_configuration_create'),
    path('payroll/configurations/<int:configuration_id>/update/',
         views.pay_configuration_update, name='pay_configuration_update'),
    path('payroll/contribution-rules/add/', views.add_contribution_rule, name='add_contribution_rule'),
    path('payroll/contribution-rules/<int:rule_id>/toggle/', views.toggle_contribution_rule, name='toggle_contribution_rule'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/adjustments/add/',
         views.add_adjustment, name='add_adjustment'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/leaves/add/',
         views.add_leave_request, name='add_leave_request'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/overtime/add/',
         views.add_overtime_entry, name='add_overtime_entry'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/review/',
         views.review_payroll_slip, name='review_payroll_slip'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/approve/',
         views.approve_payroll_slip, name='approve_payroll_slip'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/pay/',
         views.process_payment, name='process_payment'),
    path('payroll/<int:employee_id>/<int:year>/<int:month>/pdf/',
         views.download_payslip_pdf, name='download_payslip_pdf'),
]
